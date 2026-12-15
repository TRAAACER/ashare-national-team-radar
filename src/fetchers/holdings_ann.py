"""双锚点底牌采集（东财前十大实名 + cyrjg 持有人结构 + gmbd 季度总申赎 + JJGG/np-cnotice 轻元数据）与多源官方主体事件解析."""

from __future__ import annotations

import hashlib
import logging
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

import yaml
from bs4 import BeautifulSoup

from src.config import POLICY_EVENTS_SEED_PATH
from src.db import _statutory_published_at
from src.fetchers._validation import source_date
from src.fetchers.http_client import FetchPool, completed_fetches, request_with_fallback

logger = logging.getLogger(__name__)

CHENGYANG_CANDIDATE_LABEL = "北京诚旸投资（诚通旗下平台·私募产品资金权属待核）"

# 严格过滤：标题必须包含核心主体词，且最好具备动作/投资相关语境，避免“中央商场”等无关误报
STRICT_ENTITIES = [
    ("中央汇金", ["中央汇金"]),
    ("国新投资", ["国新投资", "中国国新"]),
    ("中国诚通", ["中国诚通", "诚通金控", "诚旸投资"]),
    ("证金公司", ["中国证券金融股份有限公司", "证金公司"]),
]
RELEVANT_ACTION_HINTS = [
    "增持", "减持", "ETF", "交易型开放式指数", "指数基金", "权益变动", "持股", "要约",
    "平准", "市值管理", "回购", "入股", "股份变动", "无偿划转", "股东", "稳市", "认购",
]
EXCLUDE_NOISE = [
    "债券", "付息", "兑付", "跟踪评级", "募集说明书", "售后回租", "信托", "租赁",
    "中票", "超短期融资券", "冒用", "严正声明", "不实信息", "诈骗", "辟谣", "虚假APP",
]

_ETF_SCOPE_HINTS = (
    "ETF", "etf", "交易型开放式指数", "指数基金", "基金份额", "宽基指数基金", "宽基ETF", "央企科技类指数基金",
)
_STOCK_SCOPE_HINTS = (
    "上市公司股票", "中央企业股票", "央企股票", "银行股份", "本行股份", "股份有限公司股份", "A股股份", "股票",
)
_EXECUTED_HINTS = (
    "今日买入", "今日增持", "已于近日", "已再次增持", "再次增持", "已增持", "完成增持",
    "出手增持", "扩大交易型开放式指数基金", "扩大ETF增持范围", "认购首发", "坚定增持",
)
_PLAN_ONLY_HINTS = (
    "拟增持", "拟使用", "拟于", "计划增持", "增持计划", "拟通过", "拟以",
    "将以", "将在未来", "将择机", "准备增持", "意向", "用于增持", "首批金额",
)
_NEGATION_HINTS = (
    "冒用", "严正声明", "不实", "辟谣", "谣言", "否定", "未增持", "无增持计划", "诈骗", "终止增持",
)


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


_CN_TZ = timezone(timedelta(hours=8))


def _normalize_safe_http_url(href: str, base_url: str) -> str:
    raw = (href or "").strip()
    if not raw:
        return ""
    try:
        parsed_raw = urlparse(raw)
        if parsed_raw.scheme and parsed_raw.scheme.lower() not in ("http", "https"):
            return ""
        resolved = urljoin(base_url, raw)
        parsed_res = urlparse(resolved)
        if (parsed_res.scheme.lower() not in ("http", "https") or not parsed_res.hostname
                or parsed_res.username is not None or parsed_res.port == 0):
            return ""
    except ValueError:
        return ""
    return resolved


def _parse_cninfo_pub_date(raw_ts: Any) -> str | None:
    if raw_ts is None or isinstance(raw_ts, bool):
        return None
    s = str(raw_ts).strip()
    if re.fullmatch(r"20[0-9]{6}", s):
        return source_date(f"{s[:4]}-{s[4:6]}-{s[6:]}")
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", s):
        try:
            num = float(s)
            if math.isfinite(num) and num > 0:
                sec = num / 1000.0 if num >= 1e11 else num
                value = datetime.fromtimestamp(sec, tz=_CN_TZ)
                return value.date().isoformat() if 2000 <= value.year <= 2099 else None
        except (OverflowError, OSError, ValueError):
            return None
    m = re.match(r"^(20\d{2})[-./年](\d{1,2})[-./月](\d{1,2})(?:\D|$)", s)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).strftime("%Y-%m-%d")
        except ValueError:
            return None
    return None


def _quarter_statutory_published_at(report_date: str) -> str:
    if not report_date or len(report_date) < 10:
        return report_date or ""
    yr = int(report_date[:4])
    mmdd = report_date[5:10]
    if mmdd == "03-31":
        return f"{yr}-04-25"
    if mmdd == "06-30":
        return f"{yr}-08-31"
    if mmdd == "09-30":
        return f"{yr}-10-28"
    if mmdd == "12-31":
        return f"{yr + 1}-03-31"
    return _statutory_published_at(report_date)


def is_valid_periodic_pub_date(report_date: str, pub_date: str) -> bool:
    """
    严格 PIT 披露日合法性守卫（适用于仅在年报/半年报披露的前十大实名与 cyrjg 持有人结构）：
      - 06-30 半年报/中期报告绝不可能在 7 月发布（7 月是第2季度报告！），必须 >= YYYY-08-01；
      - 12-31 年度报告绝不可能在次年 1 月发布（1 月是第4季度报告！），必须 >= (YYYY+1)-02-01；
      - 杜绝 Q2/Q4 季报披露日误覆盖 H1/年报导致 40~70 天前视泄露！
    """
    if not report_date or not pub_date or len(report_date) < 10 or len(pub_date) < 10:
        return False
    rd = report_date[:10]
    pd_s = pub_date[:10]
    if not source_date(rd) or not source_date(pd_s) or pd_s < rd:
        return False
    try:
        yr = int(rd[:4])
    except ValueError:
        return False
    mmdd = rd[5:10]
    if mmdd == "06-30":
        return pd_s >= f"{yr}-08-01"
    if mmdd == "12-31":
        return pd_s >= f"{yr + 1}-02-01"
    return True


def _reconcile_report_shares(tot_yi: float | None, ex_sh: float | None) -> int:
    """
    对账报告期总份额与交易所挂牌份额：
      - ex_sh 缺失或 tot_yi 无效 -> -1 (UNKNOWN，严禁误标 1)
      - 合理兼容场外未挂牌份额正向差（如 510310 2026Q3 场外 44,159,905 份约 +0.37%~+0.95%；原 10,002,600 份发起份额已全部赎回）：
        允许 [-max(0.05, 1.0%), +max(0.08, 2.0%)] 内判为 1 (OK)，超界判为 0 (MISMATCH)。
    """
    if ex_sh is None or tot_yi is None or tot_yi <= 0 or ex_sh <= 0:
        return -1
    ex_yi = ex_sh / 1e8
    diff = tot_yi - ex_yi
    tol_down = max(0.05, 0.010 * ex_yi)
    tol_up = max(0.08, 0.020 * ex_yi)
    return 1 if (-tol_down <= diff <= tol_up) else 0


def _infer_target_indices(text: str, entity: str = "") -> list[str]:
    t = text or ""
    out: list[str] = []
    mapping = [
        ("000300", ("沪深300", "HS300")),
        ("000016", ("上证50", "SZ50")),
        ("000010", ("上证180",)),
        ("000905", ("中证500", "ZZ500")),
        ("000852", ("中证1000", "ZZ1000")),
        ("399006", ("创业板",)),
        ("000688", ("科创50", "科创板", "科技创新")),
        ("000510", ("中证A500", "A500")),
        ("932038", ("央企科技", "科技引领")),
        ("932039", ("央企股东回报", "央企红利")),
    ]
    for idx_code, kws in mapping:
        if any(k in t for k in kws):
            out.append(idx_code)
    if not out and ("各类市场风格" in t or "扩大" in t and "ETF" in t):
        out = ["000300", "000016", "000905", "000852", "399006", "000688"]
    elif not out and entity == "中央汇金" and any(k in t for k in _ETF_SCOPE_HINTS):
        out = ["000300", "000016"]
    return out


def parse_announcement_event(
    title: str,
    org_name: str = "",
    matched_keyword: str = "",
) -> dict[str, Any]:
    """
    结构化解析国家队主体公告属性：
      主体 (entity) × 资产范围 (ETF/指数/个股/综合) × 动作 (增持/减持/持股/股权变更/表态) × 阶段 (已执行/计划/否定/其他)
    确保：
      - 股票增持公告（如 2026-07-19 国新增持股票公告）精确落入 asset_scope='个股' 且 is_executed_etf=False；
      - 减持/否定/冒用声明绝不误归入 ETF 增持或正触发事件；
      - 仅「已执行的 ETF 增持事件」置 is_executed_etf=True 供 Layer 2 严格 PIT 短窗（1~5 交易日）使用。
    """
    t = (title or "").strip()
    combined = f"{t} {org_name} {matched_keyword}"

    # 1. 主体识别
    entity = ""
    for ent_label, patterns in STRICT_ENTITIES:
        if any(p in combined for p in patterns):
            entity = ent_label
            break
    if not entity:
        if "证监会" in combined:
            entity = "证监会"
        else:
            entity = matched_keyword or org_name or "其他主体"

    # 2. 阶段判定（先判否定，再判计划 vs 已执行）
    if any(k in t for k in _NEGATION_HINTS):
        stage = "否定"
    else:
        has_exec = any(k in t for k in _EXECUTED_HINTS)
        has_plan = any(k in t for k in _PLAN_ONLY_HINTS)
        if has_exec:
            stage = "已执行"
        elif has_plan:
            stage = "计划"
        elif ("增持" in t or "买入" in t or "认购" in t) and not any(
            k in t for k in ("法律意见书", "豁免", "要约", "无偿划转", "核查意见")
        ):
            # 官方公告直接陈述“XX增持XX ETF”而无“拟/计划”字样时按已执行，个股则不激活 ETF
            stage = "已执行"
        else:
            stage = "其他"

    # 3. 动作判定（先判减持，避免“减持...ETF”被误归增持）
    if stage == "否定":
        action = "否定/澄清"
    elif "减持" in t or "退出" in t:
        action = "减持"
    elif any(k in t for k in ("增持", "买入", "认购", "平准")):
        action = "增持"
    elif any(k in t for k in ("豁免", "要约", "法律意见书", "无偿划转", "权益变动")):
        action = "股权变更"
    elif "持股" in t or "持仓" in t:
        action = "持股"
    else:
        action = "表态"

    # 4. 资产范围判定（严守 ETF vs 指数 vs 个股，防止股票增持污染 ETF 信号）
    has_etf_kw = any(k in t for k in _ETF_SCOPE_HINTS)
    has_stock_kw = any(k in t for k in _STOCK_SCOPE_HINTS)
    if has_etf_kw:
        asset_scope = "ETF"
    elif any(k in t for k in ("宽基指数", "中证", "沪深300", "上证50", "科创50", "指数产品")):
        asset_scope = "指数"
    elif has_stock_kw or any(k in t for k in ("股份", "股权", "要约", "无偿划转", "股东")):
        asset_scope = "个股"
    else:
        asset_scope = "综合"

    # 5. 展示分类（兼容全部现有分类约定，同时杜绝股票增持混入 ETF/基金增持）
    if stage == "否定":
        event_category = "澄清/风控声明"
    elif action == "减持":
        event_category = "减持/退出动态"
    elif asset_scope == "ETF" and action == "增持":
        event_category = "ETF/基金增持" if stage == "已执行" else "ETF增持计划"
    elif any(k in t for k in ("豁免", "要约", "法律意见书", "无偿划转", "详式权益变动", "简式权益变动")):
        event_category = "主体股权/要约事件"
    elif action == "增持" or "平准" in t:
        event_category = "公开增持/表态"
    else:
        event_category = "主体股权/权益动态"

    # 6. 仅“已执行的 ETF 增持（非股票/非计划/非否定/非仅核查意见）”激活短窗正事件
    is_executed_etf = bool(
        asset_scope == "ETF"
        and action == "增持"
        and stage == "已执行"
        and entity in ("中央汇金", "国新投资", "中国诚通", "证金公司")
    )

    return {
        "entity": entity,
        "asset_scope": asset_scope,
        "action": action,
        "stage": stage,
        "is_executed_etf": is_executed_etf,
        "target_indices": _infer_target_indices(t, entity) if asset_scope in ("ETF", "指数") else [],
        "event_category": event_category,
    }


def classify_announcement_category(title: str) -> str:
    """
    区分减持/退出、ETF 增持、公开表态（含股票增持）与上市公司豁免要约/股权划转事件。
    委托至结构化解析器 parse_announcement_event，确保股票增持公告绝不误归 ETF/基金增持。
    """
    parsed = parse_announcement_event(title)
    cat = parsed["event_category"]
    # 保持对含 ETF 且非减持/非否定旧单测契约一致
    if cat == "ETF增持计划":
        return "ETF/基金增持"
    return cat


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
        return "B_CANDIDATE", CHENGYANG_CANDIDATE_LABEL, "观察候选"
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
    exact_pub_dates: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """
    通过东财数据中心 RPT_F10_FUND_HOLDERTOP10 分页抓取单只 ETF 近 max_periods 期前十大实名持有人：
      - 完整保留 holder_rank 与 holder_type，杜绝同名持有人互相覆盖；
      - P0 守卫（B2）：分页途中任一页抛错即整批弃用（返回 []），严禁将残缺快照覆盖库内旧版完整快照；
      - 优先匹配 JJGG 精确公告披露日（无匹配则回退法定截止日并标 pub_date_source）。
    """
    code = etf["code"]
    all_items: list[dict[str, Any]] = []
    seen_rds_in_pages: set[str] = set()
    prior_keys: set[tuple[Any, ...]] = set()
    expected_count: int | None = None
    expected_pages: int | None = None
    previous_rd = "9999-12-31"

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
            result = payload.get("result")
            if not isinstance(result, dict) or payload.get("success") is False:
                return []
            data = result.get("data")
            if not isinstance(data, list) or not data:
                # 末页是否完整由前页元数据确认。若已请求下一页，空响应不证明上一页末期完整。
                return []
            if result.get("count") is not None:
                count = int(result["count"])
                if expected_count is not None and count != expected_count:
                    return []
                expected_count = count
            if result.get("pages") is not None:
                pages = int(result["pages"])
                if pages < page or (expected_pages is not None and pages != expected_pages):
                    return []
                expected_pages = pages
            if expected_count is not None and expected_count < len(all_items) + len(data):
                return []
            # 一期可能跨页。重复翻页、缺字段、错基金或缺名字/份额均不可提交残缺快照。
            page_keys = set()
            for it in data:
                if not isinstance(it, dict):
                    return []
                rd = source_date(it.get("REPORT_DATE"))
                if not rd or rd > previous_rd or (it.get("SECURITY_CODE") and str(it["SECURITY_CODE"]) != code):
                    return []
                previous_rd = rd
                if rd < min_rd:
                    continue
                name = str(it.get("ORG_NAME") or "").strip()
                held = _parse_float(it.get("HOLD_SHARE"))
                key = (rd, str(it.get("HOLDER_RANK")), name, held)
                if not name or held is None or held <= 0 or key in prior_keys or key in page_keys:
                    return []
                page_keys.add(key)
            prior_keys.update(page_keys)
        except Exception as e:
            logger.warning(
                "Top10 holders pagination failed for %s page %d (%s); discarding partial snapshot to protect DB.",
                code,
                page,
                e,
            )
            return []

        all_items.extend(data)
        for it in data:
            rd_p = str(it.get("REPORT_DATE", ""))[:10]
            if len(rd_p) == 10 and rd_p >= min_rd:
                seen_rds_in_pages.add(rd_p)
        oldest = min(str(x.get("REPORT_DATE", ""))[:10] for x in data)
        if oldest < min_rd or len(seen_rds_in_pages) > max_periods:
            break
        if expected_pages == page or expected_count == len(all_items):
            if expected_pages not in (None, page) or expected_count not in (None, len(all_items)):
                return []
            break
        if len(data) < 100 and expected_pages is None and expected_count is None:
            break
    else:
        # 达到页数上限但末期仍可能跨页，放弃本次刷新。
        return []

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
    pub_override = exact_pub_dates or {}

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
        if rd in pub_override and is_valid_periodic_pub_date(rd, pub_override[rd]):
            pub_at = pub_override[rd]
            pub_src = "jjgg_exact"
        elif is_std:
            pub_at = _statutory_published_at(rd)
            pub_src = "statutory_fallback"
        else:
            pub_at = max(rd, first_trade_date) if first_trade_date else rd
            pub_src = "listing_notice"

        rows.append(
            {
                "code": code,
                "etf_name": etf["name"],
                "report_date": rd,
                "published_at": pub_at,
                "pub_date_source": pub_src,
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
    exact_pub_dates_by_code: dict[str, dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    all_rows: list[dict[str, Any]] = []
    total = len(etfs)
    done = 0
    with FetchPool(max_workers=6) as pool:
        futures = {
            pool.submit(
                fetch_etf_top_holders_one,
                etf,
                entities_cfg,
                latest_closes.get(etf["code"]),
                max_periods,
                "2020-12-31",
                (first_trade_map or {}).get(etf["code"]),
                (exact_pub_dates_by_code or {}).get(etf["code"]),
            ): etf
            for etf in etfs
        }
        for fut in completed_fetches(futures):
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
          1 = internal > 0 且 |s2-100| <= 1.2 且 |s2-100| + 0.02 < |s3-100|，说明 inst 已含联接
          0 = (internal == 0 且 |s2-100| <= 1.2) 或 (internal > 0 且 |s3-100| <= 1.2 且 |s3-100| + 0.02 < |s2-100|)，说明 inst 不含联接
         -1 = 无法可靠区分（含 0 < internal <= 0.2% 时 s2 与 s3 在舍入误差 0.02pp 内打平的边界情形：保守上界不低估、不误扣）
    """
    if tot_yi is None or tot_yi <= 0 or inst_pct is None:
        return -1, None, None
    indiv = indiv_pct or 0.0
    intern = max(0.0, internal_pct or 0.0)
    s2 = inst_pct + indiv
    s3 = s2 + intern
    d2 = abs(s2 - 100.0)
    d3 = abs(s3 - 100.0)

    if intern == 0.0:
        inst_sh = round(tot_yi * 1e8 * inst_pct / 100.0, 2)
        return (0, inst_sh, inst_sh) if d2 <= 1.2 else (-1, inst_sh, inst_sh)

    # 当 internal > 0（含 0 < internal <= 0.2% 情形）按 d2 与 d3 距离 100% 的严格优胜判定，避免误判为不含联接并重复累加
    tie_tol = 0.02
    if d2 <= 1.2 and (d2 + tie_tol < d3):
        wide_sh = round(tot_yi * 1e8 * inst_pct / 100.0, 2)
        direct_sh = round(tot_yi * 1e8 * max(0.0, inst_pct - intern) / 100.0, 2)
        return 1, wide_sh, direct_sh
    if d3 <= 1.2 and (d3 + tie_tol < d2):
        direct_sh = round(tot_yi * 1e8 * inst_pct / 100.0, 2)
        wide_sh = round(tot_yi * 1e8 * min(100.0, inst_pct + intern) / 100.0, 2)
        return 0, wide_sh, direct_sh
    if min(d2, d3) <= 1.2:
        # 0 < internal <= 0.2% 且 s2/s3 在两位小数舍入容差内无法严格区分时，保守标 -1：wide 不低估、direct 不误扣
        wide_pct = min(100.0, max(inst_pct, 100.0 - indiv))
        wide_sh = round(tot_yi * 1e8 * wide_pct / 100.0, 2)
        direct_sh = round(tot_yi * 1e8 * inst_pct / 100.0, 2)
        return -1, wide_sh, direct_sh
    fallback_sh = round(tot_yi * 1e8 * inst_pct / 100.0, 2)
    return -1, fallback_sh, fallback_sh


def _nearest_exchange_share(
    exchange_shares_by_rd: dict[str, float] | None,
    sorted_ex_dates: list[str],
    target_rd: str,
) -> float | None:
    if not exchange_shares_by_rd:
        return None
    if target_rd in exchange_shares_by_rd:
        return exchange_shares_by_rd[target_rd]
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


def fetch_etf_holder_structure_one(
    code: str,
    min_rd: str = "2020-12-31",
    exchange_shares_by_rd: dict[str, float] | None = None,
    exact_pub_dates: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """
    抓取东财 FundArchivesDatas.aspx?type=cyrjg 持有人结构（2026H1+ 后实名时代官方第二锚点）：
      - ex_sh 缺失时 reconciled_ok 显式置 -1 (UNKNOWN) 而非 1；
      - 兼容场外未挂牌份额正向差（如 510310 场外约 0.44 亿份，原发起份额已全部赎回，不误杀）。
    """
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
    pub_override = exact_pub_dates or {}

    rows: list[dict[str, Any]] = []
    for tr in trs:
        tds = [_clean_html(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(tds) < 5:
            continue
        rd = tds[0][:10]
        if not source_date(rd) or rd < min_rd:
            continue
        inst_pct = _parse_float(tds[1])
        indiv_pct = _parse_float(tds[2])
        internal_pct = _parse_float(tds[3])
        tot_yi = _parse_float(tds[4])
        if tot_yi is None or tot_yi <= 0 or inst_pct is None:
            continue
        if any(v is not None and not 0 <= v <= 100 for v in (inst_pct, indiv_pct, internal_pct)):
            continue
        inst_inc, wide_sh, direct_sh = classify_cyrjg_structure(
            inst_pct, indiv_pct, internal_pct, tot_yi
        )
        ex_sh = _nearest_exchange_share(exchange_shares_by_rd, sorted_ex_dates, rd)
        reconciled_ok = _reconcile_report_shares(tot_yi, ex_sh)

        if rd in pub_override and is_valid_periodic_pub_date(rd, pub_override[rd]):
            pub_at = pub_override[rd]
            pub_src = "jjgg_exact"
        else:
            pub_at = _statutory_published_at(rd)
            pub_src = "statutory_fallback"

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
                "published_at": pub_at,
                "pub_date_source": pub_src,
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
    exact_pub_dates_by_code: dict[str, dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """6 线程并发抓取全部监控池 ETF 的东财 cyrjg 持有人结构（含 2026H1+ 机构/联接上界）."""
    all_rows: list[dict[str, Any]] = []
    total = len(etfs)
    done = 0
    with FetchPool(max_workers=6) as pool:
        futures = {
            pool.submit(
                fetch_etf_holder_structure_one,
                etf["code"],
                min_rd,
                (exchange_shares_map or {}).get(etf["code"]),
                (exact_pub_dates_by_code or {}).get(etf["code"]),
            ): etf
            for etf in etfs
        }
        for fut in completed_fetches(futures):
            etf = futures[fut]
            try:
                all_rows.extend(fut.result())
            except Exception as e:
                logger.warning("cyrjg error %s: %s", etf["code"], e)
            done += 1
            if progress_cb:
                progress_cb(done, total, f"持有人结构 cyrjg {etf['code']} ({done}/{total})")
    return all_rows


def fetch_etf_gross_flows_one(
    code: str,
    min_rd: str = "2021-06-30",
    exchange_shares_by_rd: dict[str, float] | None = None,
    exact_pub_dates: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """
    抓取东财 FundArchivesDatas.aspx?type=gmbd 季度总申购/总赎回份额：
      - 严格过滤非季末（03-31/06-30/09-30/12-31 以外）与 NULL 行；
      - 兼容场外未挂牌份额正向差（如 510310 场外约 0.44 亿份；原发起份额已全部赎回）做期末份额对账；
      - 计算季频抵消率 K/C = min(申购, 赎回) / max(申购, 赎回) 揭示净流背后双向换手。
    """
    try:
        resp = request_with_fallback(
            "GET",
            "https://fundf10.eastmoney.com/FundArchivesDatas.aspx",
            params={"type": "gmbd", "code": code},
            headers={"Referer": f"https://fundf10.eastmoney.com/gmbd_{code}.html"},
            timeout=12.0,
            retries=3,
        )
        trs = re.findall(r"<tr[^>]*>(.*?)</tr>", resp.text, re.S)
    except Exception as e:
        logger.warning("gmbd fetch failed for %s: %s", code, e)
        return []

    sorted_ex_dates = sorted(exchange_shares_by_rd.keys()) if exchange_shares_by_rd else []
    pub_override = exact_pub_dates or {}
    rows: list[dict[str, Any]] = []
    for tr in trs:
        tds = [_clean_html(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(tds) < 6:
            continue
        rd = tds[0][:10]
        if not source_date(rd) or rd < min_rd:
            continue
        if rd[5:10] not in ("03-31", "06-30", "09-30", "12-31"):
            continue
        creation_yi = _parse_float(tds[1])
        redemption_yi = _parse_float(tds[2])
        if creation_yi is None or redemption_yi is None:
            continue
        end_shares_yi = _parse_float(tds[3])
        end_nav_yi = _parse_float(tds[4])
        nav_chg_pct = _parse_float(tds[5])
        max_cr = max(abs(creation_yi), abs(redemption_yi))
        min_cr = min(abs(creation_yi), abs(redemption_yi))
        offset_ratio = round(min_cr / max_cr, 4) if max_cr > 1e-6 else 0.0
        ex_sh = _nearest_exchange_share(exchange_shares_by_rd, sorted_ex_dates, rd)
        reconciled_ok = _reconcile_report_shares(end_shares_yi, ex_sh)
        pub_at = (
            pub_override[rd]
            if (rd in pub_override and pub_override[rd] >= rd)
            else _quarter_statutory_published_at(rd)
        )
        rows.append(
            {
                "code": code,
                "report_date": rd,
                "period_creation_yi": round(creation_yi, 4),
                "period_redemption_yi": round(redemption_yi, 4),
                "end_shares_yi": round(end_shares_yi, 4) if end_shares_yi is not None else None,
                "end_nav_yi": round(end_nav_yi, 4) if end_nav_yi is not None else None,
                "nav_chg_pct": round(nav_chg_pct, 3) if nav_chg_pct is not None else None,
                "offset_ratio": offset_ratio,
                "reconciled_ok": reconciled_ok,
                "published_at": pub_at,
                "source": "eastmoney_gmbd",
            }
        )
    return rows


def fetch_all_etf_gross_flows(
    etfs: list[dict[str, Any]],
    min_rd: str = "2021-06-30",
    exchange_shares_map: dict[str, dict[str, float]] | None = None,
    exact_pub_dates_by_code: dict[str, dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    all_rows: list[dict[str, Any]] = []
    # 控制并发为 3 线程以显著降低东财 gmbd 接口 HTTP 514 限频概率
    with FetchPool(max_workers=3) as pool:
        futures = {
            pool.submit(
                fetch_etf_gross_flows_one,
                etf["code"],
                min_rd,
                (exchange_shares_map or {}).get(etf["code"]),
                (exact_pub_dates_by_code or {}).get(etf["code"]),
            ): etf
            for etf in etfs
        }
        for fut in completed_fetches(futures):
            etf = futures[fut]
            try:
                all_rows.extend(fut.result())
            except Exception as e:
                logger.warning("gmbd error %s: %s", etf["code"], e)
    return all_rows


_CN_YEAR_DIGITS = {
    "〇": "0", "零": "0", "O": "0", "o": "0",
    "一": "1", "二": "2", "三": "3", "四": "4",
    "五": "5", "六": "6", "七": "7", "八": "8", "九": "9",
}


def _parse_report_date_and_kind_from_title(title: str) -> tuple[str, str] | None:
    """
    从基金定期报告公告标题推算 (report_date, report_kind)：
      - report_kind == 'annual'     : 年度报告 / 年报 -> YYYY-12-31（唯一可发布前十大与 cyrjg 的年报口径）
      - report_kind == 'semiannual' : 中期报告 / 半年度报告 / 半年报 -> YYYY-06-30（唯一可发布前十大与 cyrjg 的中报口径）
      - report_kind == 'quarter'    : 第1~4季度报告 -> YYYY-03-31/06-30/09-30/12-31（仅用于季频 gmbd，严禁混入前十大/cyrjg！）
    """
    t = title or ""
    t_norm = re.sub(
        r"([二〇零0Oo一二三四五六七八九0-9]{4})\s*年",
        lambda m: "".join(_CN_YEAR_DIGITS.get(c, c) for c in m.group(1)) + "年",
        t,
    )
    m_yr = re.search(r"(20\d{2})年", t_norm)
    if not m_yr:
        return None
    yr = m_yr.group(1)
    # 必须先匹配季报，避免标题意外命中其他分支
    if "第1季度报告" in t_norm or "第一季度报告" in t_norm:
        return f"{yr}-03-31", "quarter"
    if "第2季度报告" in t_norm or "第二季度报告" in t_norm:
        return f"{yr}-06-30", "quarter"
    if "第3季度报告" in t_norm or "第三季度报告" in t_norm:
        return f"{yr}-09-30", "quarter"
    if "第4季度报告" in t_norm or "第四季度报告" in t_norm:
        return f"{yr}-12-31", "quarter"
    if "季度报告" in t_norm:
        return None
    if "中期报告" in t_norm or "半年度报告" in t_norm or "半年报" in t_norm:
        return f"{yr}-06-30", "semiannual"
    if "年度报告" in t_norm or "年报" in t_norm:
        return f"{yr}-12-31", "annual"
    return None


def _parse_report_date_from_title(title: str) -> str | None:
    """兼容接口：返回标准报告期 YYYY-MM-DD."""
    res = _parse_report_date_and_kind_from_title(title)
    return res[0] if res else None


def extract_pub_dates_by_kind(
    aux_events: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]]:
    """
    从 REPORT_PUB 辅助事件中严格分离：
      - periodic_pub_by_code  : 仅年报(annual)与中期报告(semiannual)，用于 etf_holdings_raw / etf_holder_structure
      - quarterly_pub_by_code : 仅季报(quarter)，用于 etf_gross_flows (eastmoney_gmbd)
    """
    periodic: dict[str, dict[str, str]] = {}
    quarterly: dict[str, dict[str, str]] = {}
    for ev in aux_events or []:
        if ev.get("event_type") != "REPORT_PUB":
            continue
        code = str(ev.get("code") or "")
        rd = str(ev.get("event_date") or "")[:10]
        pub_d = str(ev.get("published_at") or "")[:10]
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        kind = str(payload.get("report_kind") or "")
        if not kind:
            parsed = _parse_report_date_and_kind_from_title(str(ev.get("title") or ""))
            kind = parsed[1] if parsed else ""
        if not code or not source_date(rd) or not source_date(pub_d) or pub_d < rd:
            continue
        if kind in ("annual", "semiannual") and is_valid_periodic_pub_date(rd, pub_d):
            cm = periodic.setdefault(code, {})
            if rd not in cm or pub_d < cm[rd]:
                cm[rd] = pub_d
        elif kind == "quarter":
            qm = quarterly.setdefault(code, {})
            if rd not in qm or pub_d < qm[rd]:
                qm[rd] = pub_d
    return periodic, quarterly


def fetch_np_cnotice_detail(art_code: str) -> dict[str, Any]:
    """
    轻量读取东财 np-cnotice-fund 公告详情（零 PDF 依赖）：
    提取精确 notice_date / eitime、attach_url（供离线脚本使用）、security[].stock（联接多份额去重）与文本摘要。
    """
    if not art_code:
        return {}
    try:
        resp = request_with_fallback(
            "GET",
            "https://np-cnotice-fund.eastmoney.com/api/content/ann",
            params={"art_code": art_code, "client_source": "web", "page_index": "1"},
            headers={"Referer": "https://fund.eastmoney.com/"},
            timeout=10.0,
            retries=1,
        )
        data = (resp.json() or {}).get("data") or {}
        sec_list = data.get("security") or []
        stocks = sorted(
            {
                str(s.get("stock") or "").strip()
                for s in sec_list
                if isinstance(s, dict) and str(s.get("stock") or "").strip()
            }
        )
        notice_date = str(data.get("notice_date") or "")[:10]
        eitime = str(data.get("eitime") or "")[:19]
        # 若盘后 eitime >= 15:00 且晚于交易收盘，次日方可交易使用；保守取 max(notice_date, eitime[:10])
        eff_pub = max(notice_date, eitime[:10]) if (notice_date and eitime[:10]) else (notice_date or eitime[:10])
        return {
            "art_code": art_code,
            "notice_date": notice_date,
            "eitime": eitime,
            "effective_pub_date": eff_pub,
            "attach_url": str(data.get("attach_url") or ""),
            "stocks": stocks,
            "notice_title": str(data.get("notice_title") or ""),
            "notice_content": str(data.get("notice_content") or ""),
        }
    except Exception as e:
        logger.debug("np-cnotice-fund failed for %s: %s", art_code, e)
        return {}


def dedup_feeder_notices_by_security(notices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    联接基金 A/C/I 多份额共用同一份季报公告时，按 (report_date, tuple(sorted(stocks))) 与 art_code 去重，
    并提取正文单行「基金投资」金额（零 PDF 依赖）。
    """
    seen_keys: set[tuple[str, str]] = set()
    out: list[dict[str, Any]] = []
    for n in notices:
        art = str(n.get("art_code") or "")
        rd = str(n.get("report_date") or "")
        stocks = sorted({str(s).strip() for s in (n.get("stocks") or []) if str(s).strip()})
        sig = (rd, ",".join(stocks)) if stocks else (rd, art)
        if sig in seen_keys:
            continue
        seen_keys.add(sig)
        content = str(n.get("notice_content") or "")
        fund_inv_yuan: float | None = None
        # 优先匹配 §5.1 资产组合表编号行，其次匹配「基金投资」后紧跟空白/冒号的数值，严防正文「基金投资于上证50」误匹
        m_inv = re.search(r"(?:^|\n)\s*\d+\s+基金投资\s+([\d,]+(?:\.\d+)?)", content)
        if not m_inv:
            m_inv = re.search(r"基金投资[\s:：]+([\d,]+(?:\.\d+)?)", content)
        if m_inv:
            fund_inv_yuan = _parse_float(m_inv.group(1))
        out.append({**n, "stocks": stocks, "fund_investment_yuan": fund_inv_yuan})
    return out


def fetch_etf_jjgg_metadata_one(
    code: str,
    *,
    max_report_pages: int = 4,
    max_all_pages: int = 12,
    min_halt_date: str = "2021-01-01",
    resolve_cnotice: bool = False,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """
    东财 JJGG 轻量元数据采集（零 PDF 依赖）：
      1) 提取年报(annual)/中期报告(semiannual)精确公告日 exact_pub_dates[report_date] = YYYY-MM-DD
         （严格剔除第2/4季度报告，绝不用 7 月 Q2 季报日覆盖 8 月中报日或 1 月 Q4 季报日覆盖 3 月年报日！）；
      2) 同步记录季报(quarter) REPORT_PUB 供 eastmoney_gmbd 精确匹配；
      3) 提取官方 ETF 级停牌/复牌/份额折算/份额合并公告作为 HALT_SPLIT 事件供 expected_codes 严格因果豁免。
    返回 (periodic_exact_pub_dates, aux_events)
    """
    exact_pub_dates: dict[str, str] = {}
    aux_events: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    best_pub_by_kind: dict[tuple[str, str], tuple[str, str, str]] = {}

    # 1. type=3 定期报告精确披露日
    for pg in range(1, max_report_pages + 1):
        try:
            resp = request_with_fallback(
                "GET",
                "https://api.fund.eastmoney.com/f10/JJGG",
                params={"fundcode": code, "pageIndex": str(pg), "pageSize": "50", "type": "3"},
                headers={"Referer": f"https://fundf10.eastmoney.com/jjgg_{code}.html"},
                timeout=10.0,
                retries=2,
            )
            items = (resp.json() or {}).get("Data") or []
        except Exception as e:
            logger.debug("JJGG type=3 failed for %s pg %d: %s", code, pg, e)
            break
        if not isinstance(items, list) or not items:
            break
        oldest_pg = "9999-99-99"
        for it in items:
            if not isinstance(it, dict):
                continue
            title = str(it.get("TITLE") or "").strip()
            pub_d = str(it.get("PUBLISHDATEDesc") or "")[:10]
            art_id = str(it.get("ID") or "").strip()
            if not source_date(pub_d):
                continue
            if pub_d < oldest_pg:
                oldest_pg = pub_d
            parsed_rk = _parse_report_date_and_kind_from_title(title)
            if not parsed_rk:
                continue
            rd, kind = parsed_rk
            if pub_d < rd:
                continue
            # 跳过更正/提示性/延期等非正文发布公告，避免覆盖正式披露日
            if any(k in title for k in ("更正", "提示性公告", "延期", "不予")):
                continue
            eff_pub = pub_d
            if resolve_cnotice and art_id and kind in ("annual", "semiannual"):
                det = fetch_np_cnotice_detail(art_id)
                if det.get("effective_pub_date") and det["effective_pub_date"] >= rd:
                    eff_pub = det["effective_pub_date"]
            if kind in ("annual", "semiannual"):
                if not is_valid_periodic_pub_date(rd, eff_pub):
                    continue
                if rd not in exact_pub_dates or eff_pub < exact_pub_dates[rd]:
                    exact_pub_dates[rd] = eff_pub
            k_pair = (rd, kind)
            prev_best = best_pub_by_kind.get(k_pair)
            if prev_best is None or eff_pub < prev_best[0]:
                best_pub_by_kind[k_pair] = (eff_pub, title, art_id)
        if len(items) < 50 or oldest_pg < "2020-12-31":
            break

    for (rd, kind), (eff_pub, title, art_id) in sorted(best_pub_by_kind.items()):
        ev_id = f"jjgg_pub:{code}:{rd}:{kind}"
        seen_ids.add(ev_id)
        aux_events.append(
            {
                "event_id": ev_id,
                "event_type": "REPORT_PUB",
                "code": code,
                "event_date": rd,
                "published_at": eff_pub,
                "title": title,
                "source": "eastmoney_jjgg",
                "payload": {
                    "art_id": art_id,
                    "report_date": rd,
                    "report_kind": kind,
                    "pub_date": eff_pub,
                },
            }
        )

    # 2. type=0 停牌/折算/合并公告（供 expected_codes 严格因果停牌豁免；剔除纯复牌/恢复交易结果公告与停牌股票估值调整）
    halt_kws = ("停牌", "基金份额折算", "基金份额合并", "基金份额拆分", "暂停交易")
    hard_exclude_halt = (
        "估值调整",
        "调整估值",
        "估值方法",
        "停牌证券",
        "停牌股票",
        "停牌品种",
        "停牌个股",
        "停牌股票估值",
        "恢复大额申购",
        "快速赎回",
        "客服",
        "系统维护",
        "代销",
    )
    soft_exclude_halt = ("申购、赎回业务",)
    for pg in range(1, max_all_pages + 1):
        try:
            resp = request_with_fallback(
                "GET",
                "https://api.fund.eastmoney.com/f10/JJGG",
                params={"fundcode": code, "pageIndex": str(pg), "pageSize": "50", "type": "0"},
                headers={"Referer": f"https://fundf10.eastmoney.com/jjgg_{code}.html"},
                timeout=10.0,
                retries=2,
            )
            items = (resp.json() or {}).get("Data") or []
        except Exception as e:
            logger.debug("JJGG type=0 failed for %s pg %d: %s", code, pg, e)
            break
        if not isinstance(items, list) or not items:
            break
        oldest_pg = "9999-99-99"
        for it in items:
            if not isinstance(it, dict):
                continue
            title = str(it.get("TITLE") or "").strip()
            pub_d = str(it.get("PUBLISHDATEDesc") or "")[:10]
            art_id = str(it.get("ID") or "").strip()
            if not source_date(pub_d):
                continue
            if pub_d < oldest_pg:
                oldest_pg = pub_d
            if pub_d < min_halt_date:
                continue
            if not any(k in title for k in halt_kws):
                continue
            if any(k in title for k in hard_exclude_halt):
                continue
            if any(rk in title for rk in ("复牌", "恢复交易", "合并结果")) and "停牌" not in title:
                continue
            if any(k in title for k in soft_exclude_halt) and not any(
                k in title for k in ("停牌", "基金份额折算", "基金份额合并", "基金份额拆分")
            ):
                continue
            ev_id = f"jjgg_halt:{code}:{art_id or pub_d}"
            if ev_id in seen_ids:
                continue
            seen_ids.add(ev_id)
            aux_events.append(
                {
                    "event_id": ev_id,
                    "event_type": "HALT_SPLIT",
                    "code": code,
                    "event_date": pub_d,
                    "published_at": pub_d,
                    "title": title,
                    "source": "eastmoney_jjgg",
                    "payload": {"art_id": art_id, "is_split": any(k in title for k in ("折算", "合并", "拆分"))},
                }
            )
        if len(items) < 50 or oldest_pg < min_halt_date:
            break

    return exact_pub_dates, aux_events


def fetch_all_etf_jjgg_metadata(
    etfs: list[dict[str, Any]],
    *,
    max_report_pages: int = 4,
    max_all_pages: int = 12,
    min_halt_date: str = "2021-01-01",
) -> tuple[dict[str, dict[str, str]], list[dict[str, Any]]]:
    pub_map: dict[str, dict[str, str]] = {}
    all_events: list[dict[str, Any]] = []
    with FetchPool(max_workers=6) as pool:
        futures = {
            pool.submit(
                fetch_etf_jjgg_metadata_one,
                e["code"],
                max_report_pages=max_report_pages,
                max_all_pages=max_all_pages,
                min_halt_date=min_halt_date,
            ): e["code"]
            for e in etfs
        }
        for fut in completed_fetches(futures):
            code = futures[fut]
            try:
                p_dates, evs = fut.result()
                if p_dates:
                    pub_map[code] = p_dates
                all_events.extend(evs)
            except Exception as e:
                logger.debug("JJGG metadata error %s: %s", code, e)
    return pub_map, all_events


# ==============================================================================
# 官方主体事件源（CNINFO + CSRC + 中国国新 + 中国诚通 + 可审计静态种子，绝不直爬汇金 WAF）
# ==============================================================================
def load_policy_events_seed() -> list[dict[str, Any]]:
    """加载 config/policy_events_seed.yaml 静态可审计历史事件种子."""
    if not POLICY_EVENTS_SEED_PATH.exists():
        return []
    try:
        with POLICY_EVENTS_SEED_PATH.open("r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        out: list[dict[str, Any]] = []
        for ev in raw.get("events", []):
            title = str(ev.get("title") or "").strip()
            pub_d = str(ev.get("publish_date") or "")[:10]
            if not title or len(pub_d) != 10:
                continue
            parsed = parse_announcement_event(
                title,
                org_name=str(ev.get("org_name") or ""),
                matched_keyword=str(ev.get("matched_keyword") or ev.get("entity") or ""),
            )
            out.append(
                {
                    "ann_id": str(ev.get("ann_id") or f"seed:{pub_d}:{hashlib.md5(title.encode()).hexdigest()[:8]}"),
                    "publish_date": pub_d,
                    "title": title,
                    "org_name": str(ev.get("org_name") or parsed["entity"]),
                    "matched_keyword": str(ev.get("matched_keyword") or ev.get("entity") or parsed["entity"]),
                    "event_category": str(ev.get("event_category") or parsed["event_category"]),
                    "source": str(ev.get("source") or "official_seed"),
                    "asset_scope": str(ev.get("asset_scope") or parsed["asset_scope"]),
                    "market_scope": str(ev.get("market_scope") or ""),
                    "action": str(ev.get("action") or parsed["action"]),
                    "stage": str(ev.get("stage") or parsed["stage"]),
                    "target_indices": (
                        list(ev["target_indices"])
                        if "target_indices" in ev and ev["target_indices"] is not None
                        else parsed["target_indices"]
                    ),
                    "is_executed_etf": bool(ev.get("is_executed_etf", parsed["is_executed_etf"])),
                    "url": str(ev.get("url") or ""),
                }
            )
        return out
    except Exception as e:
        logger.warning("Failed to load policy_events_seed.yaml: %s", e)
        return []


def _normalize_official_date(text: str, default_year: int | None = None) -> str | None:
    s = (text or "").strip()
    m_full = re.search(r"(20\d{2})[-./年](\d{1,2})[-./月](\d{1,2})", s)
    if m_full:
        return source_date(f"{int(m_full.group(1)):04d}-{int(m_full.group(2)):02d}-{int(m_full.group(3)):02d}")
    # CRHC 格式常见为 "DD YYYY-MM"
    m_rev = re.search(r"\b(\d{2})\s+(20\d{2})-(\d{2})\b", s)
    if m_rev:
        return source_date(f"{m_rev.group(2)}-{m_rev.group(3)}-{m_rev.group(1)}")
    m_md = re.search(r"\b(\d{2})-(\d{2})\b", s)
    if m_md:
        yr = default_year or datetime.now(_CN_TZ).year
        cand = f"{yr:04d}-{m_md.group(1)}-{m_md.group(2)}"
        if cand > datetime.now(_CN_TZ).strftime("%Y-%m-%d"):
            cand = f"{yr - 1:04d}-{m_md.group(1)}-{m_md.group(2)}"
        return source_date(cand)
    return None


def _is_relevant_official_news(title: str, default_entity: str = "") -> bool:
    t = (title or "").strip()
    if len(t) < 6 or any(n in t for n in EXCLUDE_NOISE):
        return False
    has_ent = bool(default_entity) or any(p in t for _, pats in STRICT_ENTITIES for p in pats) or ("平准" in t)
    if not has_ent:
        return False
    return any(h in t for h in RELEVANT_ACTION_HINTS)


def fetch_csrc_events() -> list[dict[str, Any]]:
    """抓取证监会首页 https://www.csrc.gov.cn/（c100028 实时要闻）中的国家队/稳市/ETF 相关要闻."""
    results: list[dict[str, Any]] = []
    try:
        resp = request_with_fallback("GET", "https://www.csrc.gov.cn/", timeout=10.0, retries=1)
        resp.encoding = "utf-8"
        soup = BeautifulSoup(resp.text, "lxml")
        seen_urls: set[str] = set()
        for a in soup.find_all("a", href=True):
            href = str(a["href"]).strip()
            if "c100028" not in href or "content.shtml" not in href:
                continue
            title = a.get_text(" ", strip=True)
            if not _is_relevant_official_news(title, default_entity=""):
                continue
            full_url = _normalize_safe_http_url(href, "https://www.csrc.gov.cn/")
            if not full_url or full_url in seen_urls:
                continue
            seen_urls.add(full_url)
            li_parent = a.find_parent("li")
            ctx_txt = (li_parent.get_text(" ", strip=True) if li_parent else "") or (
                a.parent.get_text(" ", strip=True) if a.parent else ""
            )
            pub_date = _normalize_official_date(ctx_txt) or _normalize_official_date(href)
            if not pub_date:
                # 严禁将缺失日期的旧文章伪造为今日日期导致误激活官方短窗！
                continue
            parsed = parse_announcement_event(title, org_name="中国证监会")
            if parsed["stage"] == "否定":
                continue
            aid = f"csrc:{hashlib.md5(full_url.encode()).hexdigest()[:12]}"
            results.append(
                {
                    "ann_id": aid,
                    "publish_date": pub_date,
                    "title": title,
                    "org_name": "中国证监会",
                    "matched_keyword": parsed["entity"],
                    "event_category": parsed["event_category"],
                    "source": "csrc_c100028",
                    "asset_scope": parsed["asset_scope"],
                    "action": parsed["action"],
                    "stage": parsed["stage"],
                    "target_indices": parsed["target_indices"],
                    "is_executed_etf": parsed["is_executed_etf"],
                    "url": full_url,
                }
            )
    except Exception as e:
        logger.debug("CSRC official events fetch failed: %s", e)
    return results


def fetch_crhc_events() -> list[dict[str, Any]]:
    """抓取中国国新官网 xwzx（A005002001index_1.htm + JSON API）与 tzggs（A005002005index_1.htm）官方动态."""
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _add(title: str, pub_date: str, full_url: str, sub_src: str, full_text: str = "") -> None:
        cls_text = full_text or title
        if not _is_relevant_official_news(cls_text, default_entity="国新投资"):
            return
        parsed = parse_announcement_event(cls_text, org_name="中国国新", matched_keyword="国新投资")
        if parsed["stage"] == "否定":
            return
        aid = f"crhc:{hashlib.md5((pub_date + title).encode()).hexdigest()[:12]}"
        if aid in seen_ids:
            return
        seen_ids.add(aid)
        results.append(
            {
                "ann_id": aid,
                "publish_date": pub_date,
                "title": title,
                "org_name": "中国国新控股有限责任公司",
                "matched_keyword": "国新投资",
                "event_category": parsed["event_category"],
                "source": sub_src,
                "asset_scope": parsed["asset_scope"],
                "action": parsed["action"],
                "stage": parsed["stage"],
                "target_indices": parsed["target_indices"],
                "is_executed_etf": parsed["is_executed_etf"],
                "url": full_url,
            }
        )

    # 1. tzggs + xwzx 静态页
    for sub_src, page_url in (
        ("crhc_tzggs", "https://www.crhc.cn/rmzx/tzggs/A005002005index_1.htm"),
        ("crhc_xwzx", "https://www.crhc.cn/rmzx/xwzx/A005002001index_1.htm"),
    ):
        try:
            resp = request_with_fallback("GET", page_url, timeout=10.0, retries=1)
            resp.encoding = "utf-8"
            soup = BeautifulSoup(resp.text, "lxml")
            for a in soup.find_all("a", href=True):
                href = str(a["href"]).strip()
                if ".htm" not in href or "index_" in href:
                    continue
                raw_txt = a.get_text(" ", strip=True)
                if len(raw_txt) < 8:
                    continue
                full_url = _normalize_safe_http_url(href, page_url)
                if not full_url:
                    continue
                parent_txt = a.parent.get_text(" ", strip=True) if a.parent else ""
                pub_date = (
                    _normalize_official_date(raw_txt)
                    or _normalize_official_date(parent_txt)
                    or _normalize_official_date(href)
                )
                if not pub_date:
                    # 缺失日期绝不伪造今日，防止旧闻误触发短窗
                    continue
                # 清理前导 "DD YYYY-MM "，分类时保留完整全文，展示时截断至 140 字
                clean_full = re.sub(r"^\d{2}\s+20\d{2}-\d{2}\s+", "", raw_txt).strip()
                clean_title = clean_full.split(" 近期，")[0].strip()[:140]
                _add(clean_title, pub_date, full_url, sub_src, full_text=clean_full)
        except Exception as e:
            logger.debug("CRHC HTML %s fetch failed: %s", sub_src, e)

    # 2. xwzx 动态 JSON 接口（公司新闻 A005002001003）
    try:
        year = datetime.now(_CN_TZ).year
        for yr in (str(year), str(year - 1)):
            r_api = request_with_fallback(
                "POST",
                "https://www.crhc.cn/api/custom/contentApi/getContentXwzxBycode",
                json={"code": "A005002001003", "size": 25, "pageNum": 1, "pageNo": 0, "startTime": yr},
                headers={"Referer": "https://www.crhc.cn/rmzx/xwzx/A005002001index_1.htm"},
                timeout=8.0, retries=1,
            )
            if r_api.status_code != 200:
                continue
            recs = ((r_api.json() or {}).get("data") or {}).get("records") or []
            for rec in recs:
                if not isinstance(rec, dict):
                    continue
                title = str(rec.get("title") or "").strip()
                pub_date = str(rec.get("publishTime") or rec.get("pubTime") or "")[:10]
                u_path = str(rec.get("url") or rec.get("linkUrl") or "").strip()
                if not source_date(pub_date):
                    continue
                if u_path:
                    full_url = _normalize_safe_http_url(u_path, "https://www.crhc.cn/")
                    if not full_url:
                        continue
                else:
                    full_url = "https://www.crhc.cn/"
                _add(title, pub_date, full_url, "crhc_xwzx_api")
    except Exception as e:
        logger.debug("CRHC JSON API fetch skipped: %s", e)

    return results


def fetch_cct_events() -> list[dict[str, Any]]:
    """抓取中国诚通官网集团动态 https://www.cctgroup.com.cn/cctgroup/xwzx/jtdt/index.html 官方动态."""
    results: list[dict[str, Any]] = []
    try:
        cct_url = "https://www.cctgroup.com.cn/cctgroup/xwzx/jtdt/index.html"
        resp = request_with_fallback(
            "GET",
            cct_url,
            timeout=10.0,
            retries=1,
        )
        resp.encoding = "utf-8"
        soup = BeautifulSoup(resp.text, "lxml")
        seen: set[str] = set()
        for li in soup.find_all("li"):
            a = li.find("a", href=True)
            if not a:
                continue
            href = str(a["href"]).strip()
            title = a.get_text(" ", strip=True)
            if not _is_relevant_official_news(title, default_entity="中国诚通"):
                continue
            full_url = _normalize_safe_http_url(href, cct_url)
            if not full_url:
                continue
            pub_date = _normalize_official_date(li.get_text(" ", strip=True)) or _normalize_official_date(href)
            if not pub_date:
                continue
            parsed = parse_announcement_event(title, org_name="中国诚通", matched_keyword="中国诚通")
            if parsed["stage"] == "否定":
                continue
            aid = f"cct:{hashlib.md5((pub_date + title).encode()).hexdigest()[:12]}"
            if aid in seen:
                continue
            seen.add(aid)
            results.append(
                {
                    "ann_id": aid,
                    "publish_date": pub_date,
                    "title": title,
                    "org_name": "中国诚通控股集团有限公司",
                    "matched_keyword": "中国诚通",
                    "event_category": parsed["event_category"],
                    "source": "cct_jtdt",
                    "asset_scope": parsed["asset_scope"],
                    "action": parsed["action"],
                    "stage": parsed["stage"],
                    "target_indices": parsed["target_indices"],
                    "is_executed_etf": parsed["is_executed_etf"],
                    "url": full_url,
                }
            )
    except Exception as e:
        logger.debug("CCT official events fetch failed: %s", e)
    return results


def fetch_cninfo_announcements(lookback_days: int = 365) -> list[dict[str, Any]]:
    """
    从巨潮资讯网检索中央汇金、国新投资、中国诚通、证金等与增持/股权/ETF相关的正式公告，
    严格关键词清洗并输出结构化属性（主体 × 资产范围 × 动作 × 阶段）。
    """
    end_dt = datetime.now(_CN_TZ)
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
    max_pages = 10
    page_size = 50
    for tag, q in queries:
        fetched_for_q = 0
        for page_num in range(1, max_pages + 1):
            try:
                resp = request_with_fallback(
                    "GET",
                    "https://www.cninfo.com.cn/new/fulltextSearch/full",
                    params={
                        "searchkey": q,
                        "sdate": sdate,
                        "edate": edate,
                        "isfulltext": "false",
                        "sortName": "pubdate",
                        "sortType": "desc",
                        "pageNum": page_num,
                        "pageSize": page_size,
                    },
                    headers={"Referer": "https://www.cninfo.com.cn/"},
                    timeout=12.0,
                )
                payload = resp.json()
                if not isinstance(payload, dict):
                    break
                anns = payload.get("announcements") or []
            except Exception as e:
                logger.warning("CNINFO search failed for %s (page %d): %s", q, page_num, e)
                break

            if not isinstance(anns, list) or not anns:
                break

            for a in anns:
                if not isinstance(a, dict):
                    continue
                ann_id = str(a.get("announcementId") or "").strip()
                if not ann_id or ann_id in seen:
                    continue
                title = _clean_html(str(a.get("announcementTitle") or ""))
                sec_name = _clean_html(str(a.get("secName") or ""))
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

                pub_date = _parse_cninfo_pub_date(a.get("announcementTime"))
                if not pub_date:
                    # 严禁将缺失或非法时间戳伪造为今日日期 edate
                    continue

                adj_url = str(a.get("adjunctUrl") or "").lstrip("/")
                full_url = _normalize_safe_http_url(adj_url, "https://static.cninfo.com.cn/") if adj_url else ""
                parsed = parse_announcement_event(title, org_name=sec_name, matched_keyword=matched_ent or tag)
                if parsed["stage"] == "否定":
                    continue
                seen[ann_id] = {
                    "ann_id": ann_id,
                    "publish_date": pub_date,
                    "title": title,
                    "org_name": sec_name or matched_ent,
                    "matched_keyword": matched_ent or tag,
                    "event_category": parsed["event_category"],
                    "source": "cninfo",
                    "asset_scope": parsed["asset_scope"],
                    "action": parsed["action"],
                    "stage": parsed["stage"],
                    "target_indices": parsed["target_indices"],
                    "is_executed_etf": parsed["is_executed_etf"],
                    "url": full_url,
                }

            fetched_for_q += len(anns)
            total_ann = payload.get("totalAnnouncement")
            if len(anns) < page_size or payload.get("hasMore") is False:
                break
            if isinstance(total_ann, (int, float)) and fetched_for_q >= int(total_ann):
                break

    results = sorted(seen.values(), key=lambda x: x["publish_date"], reverse=True)
    return results


def fetch_all_official_events(lookback_days: int = 365) -> list[dict[str, Any]]:
    """
    聚合全部免费官方主体事件源（巨潮 + 证监会首页 c100028 + 中国国新 xwzx/tzggs + 中国诚通 jtdt + 静态可审计种子），
    按 ann_id 去重并按披露日降序排列（严禁直爬汇金 WAF 官网）。
    """
    merged: dict[str, dict[str, Any]] = {}
    for ev in load_policy_events_seed():
        merged[ev["ann_id"]] = ev
    for fn in (
        lambda: fetch_cninfo_announcements(lookback_days=lookback_days),
        fetch_csrc_events,
        fetch_crhc_events,
        fetch_cct_events,
    ):
        try:
            for ev in fn():
                merged[ev["ann_id"]] = ev
        except Exception as e:
            logger.debug("Official event fetcher error: %s", e)
    return sorted(merged.values(), key=lambda x: (x["publish_date"], x["ann_id"]), reverse=True)
