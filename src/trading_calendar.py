"""
离线确定性 A 股交易日历（基于 config/a_share_holidays.yaml）：
  - 独立于库内行情行数，彻底消除“缺日/无次日行情行导致 T 日永久卡在 WAIT 或漏检拆合/锚点缺口”的结构缺陷；
  - 仅用于 prev_trading_day / next_trading_day / on_or_before_trading_day / 区间交易日计数；
  - 严禁把未来交易日直接注入观察日评估循环。
"""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from src.config import A_SHARE_HOLIDAYS_PATH

# 单次原子替换签名、内容与元信息，避免多线程读到不同版本。
_CACHE: tuple[tuple[str, int, int], frozenset[str], dict[str, Any]] | None = None


def _to_date(d: str | date) -> date:
    if isinstance(d, datetime):
        return d.date()
    if isinstance(d, date):
        return d
    return date.fromisoformat(str(d)[:10])


def get_holidays_path() -> Path:
    return A_SHARE_HOLIDAYS_PATH


def load_holiday_calendar(path: Path | None = None) -> tuple[frozenset[str], dict[str, Any]]:
    """读取并按文件 mtime/size 缓存 A 股休市日历集合."""
    global _CACHE
    p = path or A_SHARE_HOLIDAYS_PATH
    try:
        st = p.stat()
        sig = (str(p.resolve()), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return frozenset(), {"path": str(p), "missing": True}

    cached = _CACHE
    if cached is not None and cached[0] == sig:
        return cached[1], deepcopy(cached[2])

    with p.open("r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    hset: set[str] = set()
    by_year = raw.get("holidays") or {}
    if isinstance(by_year, dict):
        for vals in by_year.values():
            if isinstance(vals, list):
                for item in vals:
                    s = str(item or "").strip()[:10]
                    if len(s) == 10:
                        hset.add(s)
    elif isinstance(by_year, list):
        for item in by_year:
            s = str(item or "").strip()[:10]
            if len(s) == 10:
                hset.add(s)

    meta = {
        "version": str(raw.get("version") or ""),
        "verified_years": list(raw.get("verified_years") or []),
        "provisional_years": list(raw.get("provisional_years") or []),
        "holiday_count": len(hset),
        "path": str(p),
    }
    holidays = frozenset(hset)
    _CACHE = (sig, holidays, meta)
    return holidays, deepcopy(meta)


def is_trading_day(d: str | date, *, holidays: frozenset[str] | None = None) -> bool:
    """判断给定日期是否为 A 股交易日（周一至周五且不在休市列表中）."""
    dt = _to_date(d)
    if dt.weekday() >= 5:
        return False
    hset = holidays if holidays is not None else load_holiday_calendar()[0]
    return dt.isoformat() not in hset


def prev_trading_day(d: str | date, *, holidays: frozenset[str] | None = None) -> str:
    """返回严格早于 d 的最近一个 A 股交易日（YYYY-MM-DD）."""
    hset = holidays if holidays is not None else load_holiday_calendar()[0]
    cur = _to_date(d) - timedelta(days=1)
    while not is_trading_day(cur, holidays=hset):
        cur -= timedelta(days=1)
    return cur.isoformat()


def next_trading_day(d: str | date, *, holidays: frozenset[str] | None = None) -> str:
    """返回严格晚于 d 的首个 A 股交易日（YYYY-MM-DD）."""
    hset = holidays if holidays is not None else load_holiday_calendar()[0]
    cur = _to_date(d) + timedelta(days=1)
    while not is_trading_day(cur, holidays=hset):
        cur += timedelta(days=1)
    return cur.isoformat()


def on_or_before_trading_day(d: str | date, *, holidays: frozenset[str] | None = None) -> str:
    """返回不晚于 d 的最近一个 A 股交易日（若 d 本身为交易日则返回 d）."""
    hset = holidays if holidays is not None else load_holiday_calendar()[0]
    cur = _to_date(d)
    while not is_trading_day(cur, holidays=hset):
        cur -= timedelta(days=1)
    return cur.isoformat()


def trading_days_between(
    start_date: str | date,
    end_date: str | date,
    *,
    holidays: frozenset[str] | None = None,
) -> list[str]:
    """返回闭区间 [start_date, end_date] 内的全部 A 股交易日升序列表."""
    d0 = _to_date(start_date)
    d1 = _to_date(end_date)
    if d1 < d0:
        return []
    hset = holidays if holidays is not None else load_holiday_calendar()[0]
    out: list[str] = []
    cur = d0
    while cur <= d1:
        if cur.weekday() < 5:
            s = cur.isoformat()
            if s not in hset:
                out.append(s)
        cur += timedelta(days=1)
    return out
