"""公开源共有的字段检查。校验公历日期，不判断交易日或推测缺失日期。"""

from __future__ import annotations

from datetime import date
from typing import Any


def source_date(raw: Any) -> str | None:
    """只接受明确的 YYYY-MM-DD 或以此开头的时间戳，避免数值被当作 Unix 纳秒。"""
    text = str(raw).strip()
    if len(text) < 10 or (len(text) > 10 and text[10] not in " T"):
        return None
    value = text[:10]
    try:
        if date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    return None
