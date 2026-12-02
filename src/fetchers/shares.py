"""官方交易所 ETF 每日总份额采集（上交所直连 + 深交所官方日频接口，严格日期校验 + 零成本池外宽基雷达旁路）."""

from __future__ import annotations

import logging
import math
import re
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from typing import Any, Callable

import akshare as ak
import pandas as pd

from src.fetchers.http_client import request_with_fallback

logger = logging.getLogger(__name__)


def _parse_positive_shares(raw_val: Any) -> float | None:
    if raw_val is None or pd.isna(raw_val):
        return None
    s = str(raw_val).strip().replace(",", "")
    if not s or s in ("-", "--", "---", "nan", "NaN", "None", "null"):
        return None
    try:
        val = float(s)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    return val

# 池外宽基发现层：匹配沪深宽基/红利/央企代表性指数 ETF，剔除货币/债券/跨境/商品/单一行业题材
BROAD_BASE_INCLUDE_RE = re.compile(
    r"(沪深300|HS300|上证50|上证180|中证500|ZZ500|中证1000|ZZ1000|中证2000|"
    r"创业板|科创50|科创100|科创200|A500|A50|中证A50|深证100|红利|央企|国企|双创50|MSCI中国A50)"
)
BROAD_BASE_EXCLUDE_RE = re.compile(
    r"(债|货币|黄金|白银|原油|商品|豆粕|纳指|标普|日经|恒生|港股|H股|香港|海外|德国|法国|沙特|"
    r"医药|医疗|半导体|芯片|新能源|光伏|军工|证券|券商|银行|酒|消费|地产|游戏|传媒|人工智能|AI|机器人|"
    r"创新药|煤炭|有色|化工|钢铁|算力|软件|通信|电力|汽车|云计算|大数据|电子|机械|计算机)"
)


def is_broad_base_etf_name(name: str) -> bool:
    nm = (name or "").strip()
    if not nm:
        return False
    if BROAD_BASE_EXCLUDE_RE.search(nm):
        return False
    return bool(BROAD_BASE_INCLUDE_RE.search(nm))


def fetch_sse_shares_for_date(
    trade_date: str,
    target_codes: set[str],
    *,
    radar_sink: list[dict[str, Any]] | None = None,
    radar_exclude_codes: set[str] | None = None,
) -> list[dict[str, Any]]:
    """
    抓取上交所指定日期 ETF 份额。
    SSE 官方接口返回 TOT_VOL 单位为【万份】，这里统一换算为【份】。
    零成本旁路：同一份回包中若提供 radar_sink，顺带记录池外宽基 ETF 份额快照供雷达发现层使用。
    """
    resp = request_with_fallback(
        "GET",
        "https://query.sse.com.cn/commonQuery.do",
        params={
            "isPagination": "true",
            "pageHelp.pageSize": "3000",
            "pageHelp.pageNo": "1",
            "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L",
            "STAT_DATE": trade_date,
        },
        headers={"Referer": "https://www.sse.com.cn/"},
        timeout=12.0,
    )
    payload = resp.json()
    if not isinstance(payload, dict):
        return []
    items = payload.get("result") or []
    rows: list[dict[str, Any]] = []
    radar_local: list[dict[str, Any]] = []
    excl = radar_exclude_codes if radar_exclude_codes is not None else target_codes

    for it in items:
        if not isinstance(it, dict):
            continue
        code = str(it.get("SEC_CODE", "")).strip()
        vol_wan = _parse_positive_shares(it.get("TOT_VOL"))
        if not code or vol_wan is None:
            continue
        shares = vol_wan * 10000.0
        if not math.isfinite(shares) or shares <= 0:
            continue
        stat_date = str(it.get("STAT_DATE") or "").strip()[:10]
        if len(stat_date) != 10:
            continue

        if code in target_codes:
            rows.append(
                {
                    "trade_date": stat_date,
                    "code": code,
                    "total_shares": shares,
                    "share_source": "sse",
                }
            )
        elif radar_sink is not None and code not in excl:
            sec_name = str(it.get("SEC_NAME") or "").strip()
            if shares >= 5e8 and is_broad_base_etf_name(sec_name):
                radar_local.append(
                    {
                        "trade_date": stat_date,
                        "code": code,
                        "name": sec_name,
                        "exchange": "SH",
                        "total_shares": shares,
                    }
                )
    if radar_sink is not None and radar_local:
        radar_sink.extend(radar_local)
    return rows


def fetch_sse_shares_for_dates(
    trade_dates: list[str],
    target_codes: set[str],
    progress_cb: Callable[[int, int, str], None] | None = None,
    *,
    radar_sink: list[dict[str, Any]] | None = None,
    radar_exclude_codes: set[str] | None = None,
) -> list[dict[str, Any]]:
    """并发抓取多个交易日的上交所 ETF 份额（可选线程安全旁路采集池外宽基快照）."""
    if not trade_dates or not target_codes:
        return []
    all_rows: list[dict[str, Any]] = []
    radar_lock = threading.Lock()
    # 池外雷达仅需保留最近 5 个交易日即可计算最新单日异动，避免 5 年全量回填时内存膨胀
    radar_dates = set(sorted(trade_dates)[-5:]) if radar_sink is not None else set()
    total = len(trade_dates)
    done = 0

    def _one(d: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        local_rad: list[dict[str, Any]] | None = [] if d in radar_dates else None
        res = fetch_sse_shares_for_date(
            d,
            target_codes,
            radar_sink=local_rad,
            radar_exclude_codes=radar_exclude_codes,
        )
        return res, local_rad or []

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(_one, d): d for d in trade_dates}
        for fut in as_completed(futures):
            d = futures[fut]
            try:
                res, rad = fut.result()
                all_rows.extend(res)
                if radar_sink is not None and rad:
                    with radar_lock:
                        radar_sink.extend(rad)
            except Exception as e:
                logger.warning("SSE shares failed for %s: %s", d, e)
            done += 1
            if progress_cb and (done % 5 == 0 or done == total):
                progress_cb(done, total, f"上交所历史份额 {d} ({done}/{total})")
    return all_rows


def fetch_szse_shares_range(
    start_date: str,
    end_date: str,
    target_codes: set[str],
    progress_cb: Callable[[int, int, str], None] | None = None,
    *,
    radar_sink: list[dict[str, Any]] | None = None,
    radar_exclude_codes: set[str] | None = None,
) -> list[dict[str, Any]]:
    """
    通过深交所官方日频接口抓取区间内全部深市 ETF 份额。
    自动按 <= 45 天分段拉取（规避深交所导出行数截断上限），单位为【份】。
    """
    if not target_codes:
        return []
    dt_start = datetime.strptime(start_date, "%Y-%m-%d")
    dt_end = datetime.strptime(end_date, "%Y-%m-%d")
    if dt_start > dt_end:
        return []

    chunks: list[tuple[str, str]] = []
    cur = dt_start
    while cur <= dt_end:
        nxt = min(dt_end, cur + timedelta(days=45))
        chunks.append((cur.strftime("%Y%m%d"), nxt.strftime("%Y%m%d")))
        cur = nxt + timedelta(days=1)

    excl = radar_exclude_codes if radar_exclude_codes is not None else target_codes
    radar_cutoff = (dt_end - timedelta(days=14)).strftime("%Y-%m-%d")
    all_rows: list[dict[str, Any]] = []
    for idx, (s_str, e_str) in enumerate(chunks, start=1):
        try:
            df = ak.fund_scale_daily_szse(start_date=s_str, end_date=e_str, symbol="ETF")
            if df is not None and not df.empty:
                df["基金代码"] = df["基金代码"].astype(str).str.strip()
                sub = df[df["基金代码"].isin(target_codes)]
                for _, r in sub.iterrows():
                    shares = _parse_positive_shares(r.get("基金份额"))
                    if shares is None:
                        continue
                    try:
                        d_norm = pd.to_datetime(r["日期"]).strftime("%Y-%m-%d")
                    except Exception:
                        continue
                    all_rows.append(
                        {
                            "trade_date": d_norm,
                            "code": r["基金代码"],
                            "total_shares": shares,
                            "share_source": "szse",
                        }
                    )
                if radar_sink is not None and idx == len(chunks):
                    name_col = next((c for c in ("基金简称", "证券简称", "基金名称") if c in df.columns), None)
                    extra_df = df[~df["基金代码"].isin(excl)]
                    for _, r in extra_df.iterrows():
                        shares = _parse_positive_shares(r.get("基金份额"))
                        if shares is None or shares < 5e8:
                            continue
                        nm = str(r.get(name_col) or "").strip() if name_col else ""
                        if not is_broad_base_etf_name(nm):
                            continue
                        try:
                            d_norm = pd.to_datetime(r["日期"]).strftime("%Y-%m-%d")
                        except Exception:
                            continue
                        if d_norm >= radar_cutoff:
                            radar_sink.append(
                                {
                                    "trade_date": d_norm,
                                    "code": r["基金代码"],
                                    "name": nm,
                                    "exchange": "SZ",
                                    "total_shares": shares,
                                }
                            )
        except Exception as e:
            logger.warning("SZSE range %s~%s failed: %s", s_str, e_str, e)
        if progress_cb:
            progress_cb(idx, len(chunks), f"深交所历史份额 {s_str}~{e_str} ({idx}/{len(chunks)})")
    return all_rows


def extract_out_of_pool_broad_base_movers(
    radar_rows: list[dict[str, Any]],
    *,
    exclude_codes: set[str] | None = None,
    min_abs_delta_yi: float = 1.0,
    min_rel_chg_pct: float = 4.0,
    top_n: int = 12,
) -> list[dict[str, Any]]:
    """
    零成本池外宽基发现层：从同一份沪深交易所全市场份额回包中识别池外宽基单日大额份额异动。
    仅用于轻观察卡片提示“池外宽基异动”，绝不计入国家队估算金额。
    """
    if not radar_rows:
        return []
    excl = exclude_codes or set()
    by_code: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for r in radar_rows:
        code = str(r.get("code") or "").strip()
        if not code or code in excl:
            continue
        td = str(r.get("trade_date") or "")[:10]
        sh = r.get("total_shares")
        if len(td) == 10 and sh is not None and float(sh) > 0:
            by_code[code][td] = {
                "code": code,
                "name": str(r.get("name") or code),
                "exchange": str(r.get("exchange") or ""),
                "trade_date": td,
                "total_shares": float(sh),
            }

    movers: list[dict[str, Any]] = []
    for code, day_map in by_code.items():
        dates = sorted(day_map.keys())
        if len(dates) < 2:
            continue
        prev_r = day_map[dates[-2]]
        curr_r = day_map[dates[-1]]
        if not is_broad_base_etf_name(str(curr_r.get("name") or "")):
            continue
        try:
            gap = (datetime.strptime(curr_r["trade_date"], "%Y-%m-%d") - datetime.strptime(prev_r["trade_date"], "%Y-%m-%d")).days
        except ValueError:
            continue
        if gap <= 0 or gap > 10:
            continue
        p_sh = prev_r["total_shares"]
        c_sh = curr_r["total_shares"]
        if p_sh <= 0:
            continue
        # 过滤极端拆合份跳变（>40% 或 <-35% 无 NAV 佐证时跳过）
        ratio = c_sh / p_sh
        if ratio > 1.40 or ratio < 0.65:
            continue
        delta_yi = (c_sh - p_sh) / 1e8
        rel_pct = (c_sh - p_sh) / p_sh * 100.0
        if abs(delta_yi) >= min_abs_delta_yi or (abs(rel_pct) >= min_rel_chg_pct and abs(delta_yi) >= 0.4):
            movers.append(
                {
                    "event_id": f"radar:{curr_r['trade_date']}:{code}",
                    "event_type": "OUT_OF_POOL_RADAR",
                    "code": code,
                    "event_date": curr_r["trade_date"],
                    "published_at": curr_r["trade_date"],
                    "title": f"{curr_r['name']} ({code}) 池外宽基份额异动 {delta_yi:+.2f}亿份 ({rel_pct:+.1f}%)",
                    "source": "exchange_full_sidecar",
                    "payload": {
                        "code": code,
                        "name": curr_r["name"],
                        "exchange": curr_r["exchange"],
                        "trade_date": curr_r["trade_date"],
                        "total_shares_yi": round(c_sh / 1e8, 2),
                        "share_delta_yi": round(delta_yi, 2),
                        "rel_change_pct": round(rel_pct, 2),
                    },
                }
            )
    movers.sort(key=lambda x: abs(x["payload"]["share_delta_yi"]), reverse=True)
    return movers[:top_n]


def fetch_szse_latest_snapshot(target_codes: set[str], trade_date: str) -> list[dict[str, Any]]:
    """
    深交所快照安全守卫：仅当返回表中自带明确有效日期列且与目标 trade_date 一致时才采纳。
    绝不把没有日期证明的旧快照伪造成目标日写入正式份额表，彻底杜绝日期污染。
    """
    try:
        df = ak.fund_etf_scale_szse()
        if df is None or df.empty:
            return []
        date_col = next((c for c in ("日期", "统计日期", "更新日期", "交易日期") if c in df.columns), None)
        if date_col is None:
            logger.info("SZSE snapshot has no effective date column; skipping to prevent date pollution.")
            return []
        df["基金代码"] = df["基金代码"].astype(str).str.strip()
        sub = df[df["基金代码"].isin(target_codes)]
        rows: list[dict[str, Any]] = []
        for _, r in sub.iterrows():
            raw_d = r.get(date_col)
            if pd.isna(raw_d):
                continue
            try:
                eff_date = pd.to_datetime(raw_d).strftime("%Y-%m-%d")
            except Exception:
                continue
            if eff_date != trade_date:
                continue
            shares = _parse_positive_shares(r.get("基金份额"))
            if shares is None:
                continue
            rows.append(
                {
                    "trade_date": eff_date,
                    "code": r["基金代码"],
                    "total_shares": shares,
                    "share_source": "szse",
                }
            )
        return rows
    except Exception as e:
        logger.warning("SZSE snapshot fallback failed: %s", e)
        return []
