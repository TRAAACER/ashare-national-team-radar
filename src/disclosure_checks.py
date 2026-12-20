"""季报离线导入与事后复核共用的数值校验。无网络访问、无存储写入、无 PDF 依赖。"""

from __future__ import annotations

from datetime import date
from typing import Any


def share_number(value: Any) -> bool:
    """只认原始非负数值，拒收布尔、非有限、超出双精度整数范围的值。"""
    return type(value) in (float, int) and 0 <= value < 2**53


def valid_quarter(quarter: str, pub: str) -> bool:
    try:
        return (date.fromisoformat(quarter).isoformat() == quarter
                and date.fromisoformat(pub).isoformat() == pub
                and quarter[5:] in ("03-31", "06-30", "09-30", "12-31") and quarter < pub)
    except (TypeError, ValueError):
        return False


def check_conservation(
    opening: float | None,
    purchase: float | None,
    redemption: float | None,
    closing: float | None,
    official_split_factor: float | None = None,
) -> tuple[bool, float]:
    """
    强制「期初 + 申购 - 赎回 = 期末」守恒校验：
      - 任一核心字段缺失或负值返回 (False, inf)；
      - 公募季报份额精确至 0.01 份，严控容差 <= 10.0 份，杜绝占比(%)误入期末份额列引发假通过；
      - A5：仅当显式传入官方公告折算比例 official_split_factor 时，额外校验折算后守恒
        |(opening + purchase - redemption) * factor - closing| <= 10.0（保留单账户上进位/四舍五入尾差，绝不自行猜比例）。
    """
    if not all(share_number(x) for x in (opening, purchase, redemption, closing)):
        return False, float("inf")
    assert opening is not None and purchase is not None and redemption is not None and closing is not None
    diff = abs((opening + purchase - redemption) - closing)
    if diff <= 10.0:
        return True, diff
    if share_number(official_split_factor) and official_split_factor and abs(official_split_factor - 1.0) > 1e-4:
        split_diff = abs((opening + purchase - redemption) * float(official_split_factor) - closing)
        if split_diff <= 10.0:
            return True, split_diff
        return False, min(diff, split_diff)
    return False, diff


def official_quarter_split_factor(code: str, report_date: str) -> float | None:
    """从 config/watchlist.yaml 读取该 (code, quarter) 对应的官方公告折算比例（未配置返回 None）."""
    if not code or not isinstance(report_date, str) or len(report_date) != 10:
        return None
    try:
        from src.config import load_watchlist

        cfg = load_watchlist()
    except (OSError, ValueError):
        return None
    yr = report_date[:4]
    mm = report_date[5:7]
    q_bounds = {"03": ("01-01", "03-31"), "06": ("04-01", "06-30"), "09": ("07-01", "09-30"), "12": ("10-01", "12-31")}
    if mm not in q_bounds:
        return None
    q_start = f"{yr}-{q_bounds[mm][0]}"
    q_end = f"{yr}-{q_bounds[mm][1]}"
    factor = 1.0
    found = False
    for item in cfg.get("official_split_factors", []):
        if str(item.get("code") or "") != code:
            continue
        td = str(item.get("trade_date") or "")[:10]
        sf = item.get("split_factor")
        pub = str(item.get("published_at") or "")
        try:
            if date.fromisoformat(pub).isoformat() != pub or date.fromisoformat(td).isoformat() != td:
                continue
        except ValueError:
            continue
        if pub <= td and q_start <= td <= q_end and share_number(sf) and sf:
            factor *= float(sf)
            found = True
    return factor if found else None


def direct_shares(payload: dict[str, Any], code: str, period: str) -> float | None:
    """只采信正向核验过的份额。若附带明细，必须能够重新验算。"""
    shares = payload.get("closing_shares")
    if not share_number(shares) or not shares or payload.get("conservation_ok") is not True:
        return None
    if payload.get("ratio_check_ok", True) is not True or payload.get("validation_eligible", 0) != 0:
        return None
    if payload.get("invalidated") or "fund_investment_yi" in payload:
        return None
    if "investor_type" in payload and not any(k in str(payload["investor_type"]) for k in ("联接", "联结")):
        return None
    if "closing_ratio_pct" in payload:
        pct = payload["closing_ratio_pct"]
        if not share_number(pct) or pct > 100:
            return None
    fields = ("opening_shares", "purchase_shares", "redemption_shares")
    if any(k in payload for k in fields):
        if not all(share_number(payload.get(k)) for k in fields):
            return None
        op, pu, red = (payload[k] for k in fields)
        if not check_conservation(op, pu, red, shares)[0]:
            factor = official_quarter_split_factor(code, period)
            if not factor or not check_conservation(op, pu, red, shares, factor)[0]:
                return None
    if "report_end_shares" in payload:
        total, pct = payload["report_end_shares"], payload.get("closing_ratio_pct")
        if (not share_number(total) or total < shares or not share_number(pct)
                or pct > 100 or payload.get("ratio_check_ok") is not True
                or abs(100.0 * shares / total - pct) > 0.01 + 1e-12):
            return None
    return shares


def nominee_shares(payload: dict[str, Any], code: str, period: str) -> int | None:
    shares = payload.get("shares")
    if (not share_number(shares) or int(shares) != shares or payload.get("source_agreement") is not True
            or payload.get("nominee", "HKSCC_NOMINEES") != "HKSCC_NOMINEES"
            or payload.get("quarter_end", period) != period or payload.get("invalidated")):
        return None
    if "sources" in payload:
        sources = payload["sources"]
        allowed = {"sse", "hkex_sh"} if code.startswith("5") else {"hkex_sz"}
        if not isinstance(sources, list) or not sources or any(
            not isinstance(item, str) or item not in allowed for item in sources
        ):
            return None
    return int(shares)
