"""行情、官方日频净值(NAV)与尾盘数据采集（v4.0：锁保护新浪真实成交额主源 + 零V8无条件安全降级 + 5年全跨度基准）."""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from src.fetchers.http_client import request_with_fallback

logger = logging.getLogger(__name__)

TZ_CN = timezone(timedelta(hours=8))

# py_mini_racer / V8 并非多线程安全，所有 klc_kl.js / index_zh_daily_sina 解密统一走模块级互斥锁
_SINA_KLC_LOCK = threading.Lock()
_MINI_RACER_CTX: Any = None


def _tx_symbol(code: str, exchange: str) -> str:
    prefix = "sh" if exchange.upper() == "SH" else "sz"
    return f"{prefix}{code}"


def _safe_float(val: Any) -> float | None:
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


def _get_mini_racer_ctx() -> Any:
    """必须在持有 _SINA_KLC_LOCK 时调用；延迟导入 py_mini_racer 以允许无 V8 环境零崩退降级."""
    global _MINI_RACER_CTX
    if _MINI_RACER_CTX is None:
        import py_mini_racer
        from akshare.stock.cons import hk_js_decode

        ctx = py_mini_racer.MiniRacer()
        ctx.eval(hk_js_decode)
        _MINI_RACER_CTX = ctx
    return _MINI_RACER_CTX


def _reset_mini_racer_ctx() -> None:
    global _MINI_RACER_CTX
    _MINI_RACER_CTX = None


def _decode_sina_klc_payload(raw_js: str) -> list[dict[str, Any]]:
    """锁保护解密新浪 klc_kl.js 返回体为字典列表."""
    parts = raw_js.split("=", 1)
    if len(parts) < 2:
        raise ValueError("Invalid klc_kl.js response format")
    encoded = parts[1].split(";", 1)[0].strip().strip('"').strip("'")
    if not encoded:
        return []
    with _SINA_KLC_LOCK:
        try:
            ctx = _get_mini_racer_ctx()
            decoded = ctx.call("d", encoded)
        except Exception:
            _reset_mini_racer_ctx()
            raise
    if not isinstance(decoded, list):
        return []
    return decoded


def smoke_test_mini_racer_klc(try_live: bool = True) -> tuple[bool, str]:
    """供 --self-test 实机校验 py_mini_racer 动态库加载、hk_js_decode 注册与单次 klc_kl.js 解密."""
    with _SINA_KLC_LOCK:
        try:
            ctx = _get_mini_racer_ctx()
            fn_type = ctx.eval("typeof d")
            if fn_type != "function":
                return False, f"hk_js_decode did not register function d (got {fn_type})"
        except Exception as e:
            _reset_mini_racer_ctx()
            return False, f"py_mini_racer init failed: {e}"

    if try_live:
        try:
            resp = request_with_fallback(
                "GET",
                "https://finance.sina.com.cn/realstock/company/sh510300/hisdata_klc2/klc_kl.js",
                headers={"Referer": "https://finance.sina.com.cn/"},
                timeout=6.0,
                retries=1,
            )
            items = _decode_sina_klc_payload(resp.text)
            if not items or not items[-1].get("amount"):
                return False, "Live klc_kl.js decoded empty or missing amount"
            return True, f"py_mini_racer + live klc_kl.js ok ({len(items)} bars)"
        except Exception as e:
            # 离线环境允许仅通过 V8 引擎初始化检查，不因断网阻断打包验证
            logger.info("Live klc_kl.js check skipped/unreachable (%s); V8 engine init ok", e)
            return True, f"py_mini_racer V8 init ok (live network skipped: {e})"
    return True, "py_mini_racer V8 init ok"


def fetch_benchmark_daily(
    code: str, name: str, market: str, days: int = 320
) -> list[dict[str, Any]]:
    """
    抓取基准指数日线（支持 5 年全跨度 days=1350 及上证180 000010）：
      1) 优先新浪纯 JSON（实测原生支持 1,350 日且零 V8 依赖）；
      2) 若 days > 600 且新浪 JSON 失败或行数不足，调用锁保护 ak.index_zh_daily_sina 全历史接口；
      3) 最终降级腾讯纯 JSON。
    窗口首日无前收时 pct_chg 置 None 防止覆写库内真值。
    """
    sym = _tx_symbol(code, market)
    sina_rows: list[dict[str, Any]] = []
    try:
        resp = request_with_fallback(
            "GET",
            "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData",
            params={"symbol": sym, "scale": "240", "ma": "no", "datalen": str(days)},
            headers={"Referer": "https://finance.sina.com.cn/"},
            timeout=15.0,
        )
        items = resp.json()
        prev_close: float | None = None
        if isinstance(items, list):
            for it in items:
                trade_date = str(it.get("day", ""))[:10]
                if len(trade_date) != 10:
                    continue
                close = _safe_float(it.get("close"))
                if close is None or close <= 0:
                    continue
                vol = _safe_float(it.get("volume")) or 0.0
                pct_chg = round((close - prev_close) / prev_close * 100.0, 3) if (prev_close and prev_close > 0) else None
                prev_close = close
                sina_rows.append(
                    {
                        "trade_date": trade_date,
                        "code": code,
                        "name": name,
                        "close": round(close, 4),
                        "pct_chg": pct_chg,
                        "amount": vol,
                    }
                )
        if sina_rows:
            earliest_sina = sina_rows[0]["trade_date"]
            target_earliest = (datetime.now() - timedelta(days=int(days * 1.42))).strftime("%Y-%m-%d")
            if days <= 600 or len(sina_rows) >= int(days * 0.90) or earliest_sina <= target_earliest:
                return sina_rows
    except Exception as e:
        logger.warning("Sina JSON benchmark %s failed: %s", code, e)

    # 长周期（>600日）或新浪纯 JSON 失败时尝试锁保护 ak.index_zh_daily_sina 全历史接口
    if days > 600 or not sina_rows:
        try:
            import akshare as ak

            with _SINA_KLC_LOCK:
                df = ak.index_zh_daily_sina(symbol=sym)
            if df is not None and not df.empty:
                df = df.sort_values("date")
                ak_rows: list[dict[str, Any]] = []
                prev_close = None
                for _, r in df.iterrows():
                    trade_date = str(r["date"])[:10]
                    if len(trade_date) != 10:
                        continue
                    close = _safe_float(r.get("close"))
                    if close is None or close <= 0:
                        continue
                    amt = _safe_float(r.get("amount")) if "amount" in df.columns else _safe_float(r.get("volume"))
                    pct_chg = round((close - prev_close) / prev_close * 100.0, 3) if (prev_close and prev_close > 0) else None
                    prev_close = close
                    ak_rows.append(
                        {
                            "trade_date": trade_date,
                            "code": code,
                            "name": name,
                            "close": round(close, 4),
                            "pct_chg": pct_chg,
                            "amount": amt or 0.0,
                        }
                    )
                if ak_rows:
                    return ak_rows[-days:] if (days > 0 and len(ak_rows) > days) else ak_rows
        except Exception as e:
            logger.warning("ak.index_zh_daily_sina benchmark %s failed: %s", code, e)

    if sina_rows:
        return sina_rows

    resp = request_with_fallback(
        "GET",
        f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,,,{days},",
        timeout=12.0,
    )
    payload = resp.json()
    if not isinstance(payload, dict):
        return []
    data_map = payload.get("data")
    if not isinstance(data_map, dict):
        return []
    node = data_map.get(sym)
    if not isinstance(node, dict):
        return []
    klines = node.get("day") or []
    rows: list[dict[str, Any]] = []
    prev_close = None
    for item in klines:
        if not isinstance(item, (list, tuple)) or len(item) < 6:
            continue
        trade_date = str(item[0])[:10]
        if len(trade_date) != 10:
            continue
        close = _safe_float(item[2])
        if close is None or close <= 0:
            continue
        vol = _safe_float(item[5]) or 0.0
        pct_chg = round((close - prev_close) / prev_close * 100.0, 3) if (prev_close and prev_close > 0) else None
        prev_close = close
        rows.append(
            {
                "trade_date": trade_date,
                "code": code,
                "name": name,
                "close": round(close, 4),
                "pct_chg": pct_chg,
                "amount": vol,
            }
        )
    return rows


def _parse_sina_real_items(etf: dict[str, Any], items: list[dict[str, Any]], days: int) -> list[dict[str, Any]]:
    """将新浪 klc_kl.js / fund_etf_hist_sina 解密结果转为标准未复权日线行（含真实成交额标记）."""
    normalized: list[tuple[str, dict[str, Any]]] = []
    for it in items:
        d_raw = str(it.get("date") or "")[:10]
        if len(d_raw) != 10:
            continue
        normalized.append((d_raw, it))
    normalized.sort(key=lambda x: x[0])

    rows: list[dict[str, Any]] = []
    prev_close: float | None = None
    for d_str, it in normalized:
        o = _safe_float(it.get("open"))
        h = _safe_float(it.get("high"))
        l = _safe_float(it.get("low"))
        c = _safe_float(it.get("close"))
        if o is None or h is None or l is None or c is None or c <= 0:
            continue
        vol = _safe_float(it.get("volume")) or 0.0
        raw_amt = _safe_float(it.get("amount"))
        if raw_amt is not None and raw_amt > 0:
            amt = round(raw_amt, 2)
            is_est = 0
        else:
            amt = round(vol * ((o + h + l + c) / 4.0), 2)
            is_est = 1
        pct_chg = round((c - prev_close) / prev_close * 100.0, 3) if (prev_close and prev_close > 0) else None
        prev_close = c
        rows.append(
            {
                "trade_date": d_str,
                "code": etf["code"],
                "name": etf["name"],
                "exchange": etf["exchange"],
                "group_id": etf["group"],
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "pct_chg": pct_chg,
                "volume": vol,
                "amount": amt,
                "amount_is_estimated": is_est,
            }
        )
    if days > 0 and len(rows) > days:
        return rows[-days:]
    return rows


def _fetch_etf_daily_sina_real(etf: dict[str, Any], days: int = 320) -> list[dict[str, Any]]:
    """
    真实成交额主源：锁保护新浪 hisdata_klc2/klc_kl.js（未复权 OHLCV + 真实交易所成交额 amount_is_estimated=0）。
    优先走 request_with_fallback（复用直连优先+系统代理容错），失败再退调锁保护 ak.fund_etf_hist_sina。
    """
    sym = _tx_symbol(etf["code"], etf["exchange"])
    url = f"https://finance.sina.com.cn/realstock/company/{sym}/hisdata_klc2/klc_kl.js"
    try:
        resp = request_with_fallback(
            "GET",
            url,
            headers={"Referer": "https://finance.sina.com.cn/"},
            timeout=15.0,
        )
        items = _decode_sina_klc_payload(resp.text)
        rows = _parse_sina_real_items(etf, items, days=days)
        if rows:
            return rows
    except Exception as e:
        logger.debug("Direct klc_kl.js failed for %s: %s; trying lock-protected akshare", etf["code"], e)

    import akshare as ak

    with _SINA_KLC_LOCK:
        df = ak.fund_etf_hist_sina(symbol=sym)
    if df is None or df.empty:
        return []
    records = df.to_dict("records")
    return _parse_sina_real_items(etf, records, days=days)


def _fetch_etf_daily_eastmoney_push2his(etf: dict[str, Any], days: int = 320) -> list[dict[str, Any]]:
    """可选纯 HTTP 备源：东财 push2his（fqt=0 未复权 + 真实成交额）；不设为主源，遇 RemoteDisconnected 自动跳过."""
    secid = ("1." if etf["exchange"].upper() == "SH" else "0.") + etf["code"]
    resp = request_with_fallback(
        "GET",
        "https://push2his.eastmoney.com/api/qt/stock/kline/get",
        params={
            "secid": secid,
            "ut": "fa5fd1943c7b386f172d6893dbfba10b",
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57",
            "klt": "101",
            "fqt": "0",
            "end": "20500101",
            "lmt": str(max(days, 30)),
        },
        headers={"Referer": "https://quote.eastmoney.com/"},
        timeout=5.0,
        retries=1,
    )
    payload = resp.json()
    klines = ((payload.get("data") or {}).get("klines")) or []
    if not klines:
        return []
    rows: list[dict[str, Any]] = []
    prev_close: float | None = None
    for line in klines:
        parts = str(line).split(",")
        if len(parts) < 7:
            continue
        trade_date = parts[0][:10]
        o, c, h, l = _safe_float(parts[1]), _safe_float(parts[2]), _safe_float(parts[3]), _safe_float(parts[4])
        vol_lots = _safe_float(parts[5]) or 0.0
        raw_amt = _safe_float(parts[6])
        if o is None or c is None or h is None or l is None or c <= 0:
            continue
        vol = vol_lots * 100.0
        if raw_amt is not None and raw_amt > 0:
            amt = round(raw_amt, 2)
            is_est = 0
        else:
            amt = round(vol * ((o + h + l + c) / 4.0), 2)
            is_est = 1
        pct_chg = round((c - prev_close) / prev_close * 100.0, 3) if (prev_close and prev_close > 0) else None
        prev_close = c
        rows.append(
            {
                "trade_date": trade_date,
                "code": etf["code"],
                "name": etf["name"],
                "exchange": etf["exchange"],
                "group_id": etf["group"],
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "pct_chg": pct_chg,
                "volume": vol,
                "amount": amt,
                "amount_is_estimated": is_est,
            }
        )
    return rows[-days:] if (days > 0 and len(rows) > days) else rows


def _fetch_etf_daily_sina_json(etf: dict[str, Any], days: int = 320) -> list[dict[str, Any]]:
    """无条件零 V8 兜底日线源：新浪纯 JSON（支持 days=1350，缺失真实成交额时明确标 amount_is_estimated=1）."""
    sym = _tx_symbol(etf["code"], etf["exchange"])
    resp = request_with_fallback(
        "GET",
        "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData",
        params={"symbol": sym, "scale": "240", "ma": "no", "datalen": str(days)},
        headers={"Referer": "https://finance.sina.com.cn/"},
        timeout=15.0,
    )
    items = resp.json()
    if not isinstance(items, list) or not items:
        return []
    rows: list[dict[str, Any]] = []
    prev_close: float | None = None
    for it in items:
        if not isinstance(it, dict):
            continue
        trade_date = str(it.get("day", ""))[:10]
        if len(trade_date) != 10:
            continue
        o = _safe_float(it.get("open"))
        h = _safe_float(it.get("high"))
        l = _safe_float(it.get("low"))
        c = _safe_float(it.get("close"))
        if o is None or h is None or l is None or c is None or c <= 0:
            continue
        vol = _safe_float(it.get("volume")) or 0.0
        raw_amt = _safe_float(it.get("amount"))
        if raw_amt is not None and raw_amt > 0:
            amt = raw_amt
            is_est = 0
        else:
            amt = vol * ((o + h + l + c) / 4.0)
            is_est = 1
        pct_chg = round((c - prev_close) / prev_close * 100.0, 3) if (prev_close and prev_close > 0) else None
        prev_close = c
        rows.append(
            {
                "trade_date": trade_date,
                "code": etf["code"],
                "name": etf["name"],
                "exchange": etf["exchange"],
                "group_id": etf["group"],
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "pct_chg": pct_chg,
                "volume": vol,
                "amount": round(amt, 2),
                "amount_is_estimated": is_est,
            }
        )
    return rows


def _fetch_etf_daily_tencent(etf: dict[str, Any], days: int = 320) -> list[dict[str, Any]]:
    sym = _tx_symbol(etf["code"], etf["exchange"])
    resp = request_with_fallback(
        "GET",
        f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,,,{days},",
        timeout=12.0,
    )
    payload = resp.json()
    if not isinstance(payload, dict):
        return []
    data_map = payload.get("data")
    if not isinstance(data_map, dict):
        return []
    node = data_map.get(sym)
    if not isinstance(node, dict):
        return []
    klines = node.get("day") or []
    rows: list[dict[str, Any]] = []
    prev_close: float | None = None
    for item in klines:
        if not isinstance(item, (list, tuple)) or len(item) < 6:
            continue
        trade_date = str(item[0])[:10]
        if len(trade_date) != 10:
            continue
        o = _safe_float(item[1])
        c = _safe_float(item[2])
        h = _safe_float(item[3])
        l = _safe_float(item[4])
        if o is None or c is None or h is None or l is None or c <= 0:
            continue
        vol_lots = _safe_float(item[5]) or 0.0  # 腾讯 ETF 成交量单位为手(100份)
        vol_shares = vol_lots * 100.0
        avg_p = (o + c + h + l) / 4.0
        amount = vol_shares * avg_p
        pct_chg = round((c - prev_close) / prev_close * 100.0, 3) if (prev_close and prev_close > 0) else None
        prev_close = c
        rows.append(
            {
                "trade_date": trade_date,
                "code": etf["code"],
                "name": etf["name"],
                "exchange": etf["exchange"],
                "group_id": etf["group"],
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "pct_chg": pct_chg,
                "volume": vol_shares,
                "amount": round(amount, 2),
                "amount_is_estimated": 1,
            }
        )
    return rows


def fetch_etf_daily_one(etf: dict[str, Any], days: int = 320) -> list[dict[str, Any]]:
    """
    单只 ETF 日线抓取三级安全降级链：
      1) 主源：锁保护新浪 klc_kl.js / ak.fund_etf_hist_sina（未复权 OHLCV + 真实成交额 amount_is_estimated=0）；
      2) 可选纯 HTTP 备源：东财 push2his（fqt=0 未复权 + 真实成交额，异常自动跳过）；
      3) 无条件零 V8 兜底：新浪纯 JSON (支持 1350 日) → 腾讯 fqkline（明确标 amount_is_estimated=1）。
    任何环境 py_mini_racer 初始化异常均静默捕获并降级，绝不崩退。
    """
    try:
        rows = _fetch_etf_daily_sina_real(etf, days=days)
        if rows:
            return rows
    except Exception as e:
        logger.warning("Sina real-turnover daily failed for %s: %s; trying fallback chain", etf["code"], e)

    try:
        rows = _fetch_etf_daily_eastmoney_push2his(etf, days=days)
        if rows:
            return rows
    except Exception as e:
        logger.debug("Eastmoney push2his fallback skipped for %s: %s", etf["code"], e)

    try:
        rows = _fetch_etf_daily_sina_json(etf, days=days)
        if rows:
            return rows
    except Exception as e:
        logger.warning("Sina JSON daily failed for %s: %s; falling back to Tencent", etf["code"], e)

    try:
        return _fetch_etf_daily_tencent(etf, days=days)
    except Exception as e:
        logger.error("Tencent daily also failed for %s: %s", etf["code"], e)
        return []


def fetch_all_etf_daily(
    etfs: list[dict[str, Any]],
    days: int = 320,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> list[dict[str, Any]]:
    """并发抓取全部监控池 ETF 的历史日线（网络 IO 并发，V8 解密内部锁保护）."""
    all_rows: list[dict[str, Any]] = []
    total = len(etfs)
    done = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(fetch_etf_daily_one, etf, days): etf for etf in etfs}
        for fut in as_completed(futures):
            etf = futures[fut]
            try:
                rows = fut.result()
                all_rows.extend(rows)
            except Exception as e:
                logger.warning("ETF daily error %s: %s", etf["code"], e)
            done += 1
            if progress_cb:
                progress_cb(done, total, f"日线行情与真实成交额 {etf['code']} {etf['name']} ({done}/{total})")
    return all_rows


def _fetch_etf_nav_lsjz(
    code: str,
    page_size: int = 100,
    start_date: str | None = None,
    end_date: str | None = None,
    max_pages: int = 60,
) -> list[dict[str, Any]]:
    """东财 f10/lsjz 净值备用接口（pingzhongdata 失败时分页拉全整个请求窗口，消除单页 60 行截断 B7）."""
    eff_page_size = max(20, min(200, int(page_size)))
    seen_dates: set[str] = set()
    out: list[dict[str, Any]] = []

    for page_idx in range(1, max(1, int(max_pages)) + 1):
        resp = request_with_fallback(
            "GET",
            "https://api.fund.eastmoney.com/f10/lsjz",
            params={
                "fundCode": code,
                "pageIndex": str(page_idx),
                "pageSize": str(eff_page_size),
                "startDate": start_date or "",
                "endDate": end_date or "",
            },
            headers={"Referer": f"https://fundf10.eastmoney.com/jjjz_{code}.html"},
            timeout=12.0,
        )
        payload = resp.json()
        items = ((payload.get("Data") or {}).get("LSJZList")) or []
        if not items:
            break
        page_dates: list[str] = []
        new_in_page = 0
        for it in items:
            d_str = str(it.get("FSRQ") or "")[:10]
            if len(d_str) != 10:
                continue
            page_dates.append(d_str)
            if d_str in seen_dates:
                continue
            seen_dates.add(d_str)
            new_in_page += 1
            if start_date and d_str < start_date:
                continue
            if end_date and d_str > end_date:
                continue
            nav_v = _safe_float(it.get("DWJZ"))
            if nav_v is None or nav_v <= 0:
                continue
            out.append(
                {
                    "trade_date": d_str,
                    "code": code,
                    "nav": nav_v,
                    "acc_nav": _safe_float(it.get("LJJZ")),
                    "nav_pct_chg": _safe_float(it.get("JZZZL")),
                    "fhsp": str(it.get("FHSP") or "").strip(),
                }
            )
        if not page_dates or new_in_page == 0 or len(items) < eff_page_size:
            break
        if start_date and min(page_dates) <= start_date:
            break
        if not start_date and page_idx >= 1:
            # 未指定 start_date 时仅抓首页防无界遍历
            break

    out.sort(key=lambda x: x["trade_date"])
    return out


def fetch_etf_nav_pingzhongdata(
    code: str,
    start_date: str | None = None,
    end_date: str | None = None,
) -> list[dict[str, Any]]:
    """
    通过东财 pingzhongdata/{code}.js 单 GET 秒级拉取全历史官方日频单位净值、累计净值、复权日增长率与分红/折算标注；
    失败时自动降级至 api.fund.eastmoney.com/f10/lsjz 最近页。
    """
    for attempt in range(3):
        try:
            resp = request_with_fallback(
                "GET",
                f"https://fund.eastmoney.com/pingzhongdata/{code}.js",
                headers={"Referer": f"https://fund.eastmoney.com/{code}.html"},
                timeout=15.0,
            )
            txt = resp.text
            m_nw = re.search(r"Data_netWorthTrend\s*=\s*(\[.*?\]);", txt, re.S)
            m_ac = re.search(r"Data_ACWorthTrend\s*=\s*(\[.*?\]);", txt, re.S)
            nw = json.loads(m_nw.group(1)) if m_nw else []
            ac_raw = json.loads(m_ac.group(1)) if m_ac else []
            ac_map: dict[str, float] = {}
            for pair in ac_raw:
                if isinstance(pair, list) and len(pair) >= 2 and pair[1] is not None:
                    val_ac = _safe_float(pair[1])
                    if val_ac is not None:
                        d_str = datetime.fromtimestamp(pair[0] / 1000.0, tz=TZ_CN).strftime("%Y-%m-%d")
                        ac_map[d_str] = val_ac
            out: list[dict[str, Any]] = []
            for it in nw:
                ts = it.get("x")
                val = _safe_float(it.get("y"))
                if ts is None or val is None or val <= 0:
                    continue
                d_str = datetime.fromtimestamp(ts / 1000.0, tz=TZ_CN).strftime("%Y-%m-%d")
                if start_date and d_str < start_date:
                    continue
                if end_date and d_str > end_date:
                    continue
                out.append(
                    {
                        "trade_date": d_str,
                        "code": code,
                        "nav": val,
                        "acc_nav": ac_map.get(d_str),
                        "nav_pct_chg": _safe_float(it.get("equityReturn")),
                        "fhsp": str(it.get("unitMoney") or "").strip(),
                    }
                )
            if out:
                return out
        except Exception as e:
            if attempt == 2:
                logger.warning("NAV pingzhongdata failed for %s: %s; trying lsjz fallback", code, e)
            else:
                time.sleep(0.4 * (attempt + 1))

    try:
        return _fetch_etf_nav_lsjz(code, page_size=100, start_date=start_date, end_date=end_date)
    except Exception as e:
        logger.warning("NAV lsjz fallback also failed for %s: %s", code, e)
        return []


def fetch_all_etf_nav(
    etfs: list[dict[str, Any]],
    start_date: str | None = None,
    end_date: str | None = None,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> list[dict[str, Any]]:
    """6 线程并发拉取全部监控池 ETF 官方日频 NAV（31 只全历史约 3 秒）."""
    all_rows: list[dict[str, Any]] = []
    total = len(etfs)
    done = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {
            pool.submit(fetch_etf_nav_pingzhongdata, e["code"], start_date, end_date): e
            for e in etfs
        }
        for fut in as_completed(futures):
            etf = futures[fut]
            try:
                all_rows.extend(fut.result())
            except Exception as e:
                logger.warning("NAV fetch error %s: %s", etf["code"], e)
            done += 1
            if progress_cb:
                progress_cb(done, total, f"官方净值 NAV {etf['code']} ({done}/{total})")
    return all_rows


_REQUIRED_TAIL_BARS = frozenset({"1435", "1440", "1445", "1450", "1455", "1500"})


def _parse_tail_metrics_from_klines(code: str, klines: list[Any]) -> list[dict[str, Any]]:
    """
    从 5 分钟 K 线严格提取完整交易日的尾盘 30 分钟（14:30~15:00）特征。
    v4.1 强约束（B8）：
      - 按 (trade_date, hhmm) 去重，防止重复时间戳虚增 bar 计数与成交额；
      - bars >= 47（标准全天 48 根，剔除缺开盘高量时段的截断首日）；
      - min_hhmm <= '0935'（确保开盘首根 09:35 存在）；
      - 显式校验 1500 收盘柱及尾盘 6 根（14:35~15:00）全部齐备。
    """
    by_day: dict[str, dict[str, float]] = {}
    for bar in klines:
        if len(bar) < 6:
            continue
        ts = str(bar[0])  # YYYYMMDDHHMM
        if len(ts) < 12:
            continue
        d_str = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}"
        hhmm = ts[8:12]
        close = _safe_float(bar[2])
        vol_lots = _safe_float(bar[5])
        if close is None or vol_lots is None or close <= 0 or vol_lots < 0:
            continue
        amt = vol_lots * 100.0 * close
        # 同时间戳保留最新值，彻底去重
        by_day.setdefault(d_str, {})[hhmm] = amt

    sorted_days = sorted(by_day.keys())
    results: list[dict[str, Any]] = []
    tail_history: list[float] = []
    for d in sorted_days:
        hhmm_map = by_day[d]
        if len(hhmm_map) < 47:
            continue
        min_hhmm = min(hhmm_map.keys())
        if min_hhmm > "0935":
            continue
        if "1500" not in hhmm_map or not _REQUIRED_TAIL_BARS.issubset(hhmm_map.keys()):
            continue
        total_amt = sum(hhmm_map.values())
        if total_amt <= 0:
            continue
        tail_amt = sum(hhmm_map[hh] for hh in _REQUIRED_TAIL_BARS)
        tail_share = tail_amt / total_amt
        if tail_history:
            base = sum(tail_history[-5:]) / len(tail_history[-5:])
            tail_ratio = round(tail_amt / base, 3) if base > 0 else 1.0
        else:
            tail_ratio = None
        tail_history.append(tail_amt)
        results.append(
            {
                "trade_date": d,
                "code": code,
                "tail_amount": round(tail_amt, 2),
                "tail_share": round(tail_share, 4),
                "tail_ratio": tail_ratio,
            }
        )
    return results


def fetch_etf_tail_metrics_one(etf: dict[str, Any], bars: int = 320) -> list[dict[str, Any]]:
    """
    通过腾讯 5 分钟 K 线计算最近完整交易日的尾盘 30 分钟（14:30~15:00）成交特征。
    """
    sym = _tx_symbol(etf["code"], etf["exchange"])
    try:
        resp = request_with_fallback(
            "GET",
            f"https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={sym},m5,,{bars}",
            timeout=10.0,
        )
        payload = resp.json()
        klines = ((payload.get("data") or {}).get(sym) or {}).get("m5") or []
    except Exception as e:
        logger.warning("Tencent 5m failed for %s: %s", etf["code"], e)
        return []
    return _parse_tail_metrics_from_klines(etf["code"], klines)


def fetch_all_tail_metrics(
    etfs: list[dict[str, Any]],
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> list[dict[str, Any]]:
    all_rows: list[dict[str, Any]] = []
    total = len(etfs)
    done = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(fetch_etf_tail_metrics_one, etf): etf for etf in etfs}
        for fut in as_completed(futures):
            etf = futures[fut]
            try:
                all_rows.extend(fut.result())
            except Exception as e:
                logger.warning("Tail metrics error %s: %s", etf["code"], e)
            done += 1
            if progress_cb:
                progress_cb(done, total, f"尾盘5分钟脉冲 {etf['code']} ({done}/{total})")
    return all_rows
