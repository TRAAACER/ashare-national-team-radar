"""方案 B + 选项 2A 回归测试：消除 tail/volume/fhsp/gmbd 伪修订、幂等清理与周一 2026-12-21 定格仿真."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.analysis_primitives import detect_split_factor
from src.analyzer import NationalTeamAnalyzer
from src.config import get_etf_map, load_watchlist
from src.db import Database, _quarter_statutory_published_at, _statutory_published_at
from src.fetchers import market
from src.fetchers.market import (
    _fetch_etf_nav_lsjz,
    _normalize_lsjz_fhsp,
    _parse_nav_trends,
    _parse_tail_metrics_from_klines,
)
from src.sidecar_evidence import (
    BEIJING_TZ,
    HS300_SIDECAR_CODES,
    compute_reduction_bound_post_review,
    compute_reduction_lower_bound_series,
)
from src.sync_service import SyncService
from src.trading_calendar import trading_days_between

PROD_DB = Path(__file__).resolve().parent.parent / "data" / "gjdjk.db"
HAS_PROD_DB = PROD_DB.exists()
EXPECTED_BASELINE_SHA256 = "67511d66303a34b79d3c15072c57141d74a687184c748dd3c993523bd2ab6ab6"


def _make_full_day_m5_bars(day_yyyymmdd: str, *, base_vol: float = 100.0, tail_vol: float = 100.0) -> list[list[str]]:
    bars: list[list[str]] = []
    for hhmm in sorted(market._TRADING_BARS):
        vol = tail_vol if hhmm in market._REQUIRED_TAIL_BARS else base_vol
        bars.append([f"{day_yyyymmdd}{hhmm}", "4.0", "4.0", "4.0", "4.0", str(vol)])
    return bars


def test_etf_daily_non_core_tail_and_volume_updates_never_log_revisions(tmp_path: Path) -> None:
    db = Database(tmp_path / "non_core_audit.db")
    day = "2026-12-18"
    t1 = "2026-12-18T18:00:00+08:00"
    t2 = "2026-12-19T00:17:57+08:00"
    t3 = "2026-12-19T08:00:00+08:00"

    with patch("src.db._now_bj_iso", return_value=t1):
        db.upsert_etf_daily_rows(
            [
                {
                    "trade_date": day,
                    "code": "510300",
                    "close": 4.0,
                    "pct_chg": 0.5,
                    "volume": 100_000.0,
                    "amount": 400_000.0,
                    "nav": 4.01,
                    "nav_pct_chg": 0.45,
                    "total_shares": 1e10,
                    "share_source": "sse",
                    "fhsp": "",
                    "tail_amount": 50_000.0,
                    "tail_share": 0.125,
                    "tail_ratio": 1.05,
                }
            ]
        )

    # 跨源 volume 抖动 + tail_* 变动均正常落库，但严禁写入 input_revision_log 或污染 last_revised_at
    with patch("src.db._now_bj_iso", return_value=t2):
        db.upsert_etf_daily_rows(
            [
                {
                    "trade_date": day,
                    "code": "510300",
                    "close": 4.0,
                    "pct_chg": 0.5,
                    "volume": 101_234.0,
                    "amount": 400_000.0,
                    "tail_amount": 55_000.0,
                    "tail_share": 0.1375,
                    "tail_ratio": 1.42,
                }
            ]
        )
        db.patch_etf_daily_rows(
            [
                {
                    "trade_date": day,
                    "code": "510300",
                    "tail_amount": 58_000.0,
                    "tail_share": 0.145,
                    "tail_ratio": 0.91,
                }
            ]
        )

    row = db.get_etf_daily_by_date(day)[0]
    assert row["volume"] == 101_234.0
    assert row["tail_amount"] == 58_000.0
    assert row["tail_share"] == 0.145
    assert row["tail_ratio"] == 1.42  # patch 不覆写已有非 NULL 的 tail_ratio
    assert row["last_revised_at"] is None
    assert db.count_input_revision_logs() == 0

    # 核心输入字段实质变动仍必须严格审计
    with patch("src.db._now_bj_iso", return_value=t3):
        db.patch_etf_daily_rows(
            [{"trade_date": day, "code": "510300", "total_shares": 1.01e10, "share_source": "sse"}]
        )
    row_after = db.get_etf_daily_by_date(day)[0]
    assert row_after["last_revised_at"] == t3
    revs = db.get_input_revision_logs(table_name="etf_daily", record_key=f"{day}:510300")
    assert [r["field_name"] for r in revs] == ["total_shares"]


def test_patch_etf_daily_tail_ratio_coalesce_preserves_recomputed_value_while_upsert_compatible(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "tail_coalesce.db")
    day = "2026-12-18"
    db.upsert_etf_daily_rows([{"trade_date": day, "code": "510300", "close": 4.0, "amount": 1e8}])

    # 1. 冷启动 NULL 时，patch 允许填入 tail_ratio
    db.patch_etf_daily_rows(
        [{"trade_date": day, "code": "510300", "tail_amount": 1e7, "tail_share": 0.1, "tail_ratio": 1.23}]
    )
    assert db.get_etf_daily_by_date(day)[0]["tail_ratio"] == 1.23

    # 2. analyzer 派生写回全历史 5 日真值 1.85 后，patch 短窗值 0.77 不得覆写
    db.update_etf_derived_rows(
        [{"trade_date": day, "code": "510300", "tail_ma5": 5.4e6, "tail_ratio": 1.85, "flow_status": "ok"}]
    )
    assert db.get_etf_daily_by_date(day)[0]["tail_ratio"] == 1.85

    db.patch_etf_daily_rows(
        [{"trade_date": day, "code": "510300", "tail_amount": 1.1e7, "tail_share": 0.11, "tail_ratio": 0.77}]
    )
    row = db.get_etf_daily_by_date(day)[0]
    assert row["tail_ratio"] == 1.85
    assert row["tail_amount"] == 1.1e7
    assert row["tail_share"] == 0.11

    # 3. upsert_etf_daily_rows 保留原覆写语义以兼容既有单测
    db.upsert_etf_daily_rows([{"trade_date": day, "code": "510300", "close": 4.0, "tail_ratio": 2.05}])
    assert db.get_etf_daily_by_date(day)[0]["tail_ratio"] == 2.05
    assert db.count_input_revision_logs() == 0


def test_parse_tail_metrics_requires_five_full_prior_days_for_tail_ratio() -> None:
    days = [
        ("20261209", 100.0),
        ("20261210", 200.0),
        ("20261211", 300.0),
        ("20261214", 400.0),
        ("20261215", 500.0),
        ("20261216", 600.0),  # prev 5 avg = 300 -> ratio = 2.0
        ("20261217", 400.0),  # prev 5 avg (200..600) = 400 -> ratio = 1.0
    ]
    klines: list[list[str]] = []
    for day_str, tv in days:
        klines.extend(_make_full_day_m5_bars(day_str, base_vol=100.0, tail_vol=tv))

    parsed = _parse_tail_metrics_from_klines("510300", klines)
    assert len(parsed) == 7
    # 前 5 个完整日（历史不足 5 日）一律返回 None，不再产出 1~4 日截断值
    for idx in range(5):
        assert parsed[idx]["tail_ratio"] is None, f"Day index {idx} should have tail_ratio=None"
    assert parsed[5]["tail_ratio"] == pytest.approx(2.0, abs=1e-6)
    assert parsed[6]["tail_ratio"] == pytest.approx(1.0, abs=1e-6)


def test_fhsp_cross_source_semantic_normalization_and_lsjz_prefix(tmp_path: Path) -> None:
    # 1. _normalize_lsjz_fhsp 前缀规范补齐与幂等性
    assert _normalize_lsjz_fhsp("") == ""
    assert _normalize_lsjz_fhsp(None) == ""
    assert _normalize_lsjz_fhsp("每份派现金0.0500元") == "分红：每份派现金0.0500元"
    assert _normalize_lsjz_fhsp("每10份派息0.50元") == "分红：每10份派息0.50元"
    assert _normalize_lsjz_fhsp("每份派发现金红利0.05元") == "分红：每份派发现金红利0.05元"
    assert _normalize_lsjz_fhsp("每10份派发红利0.50元") == "分红：每10份派发红利0.50元"
    assert _normalize_lsjz_fhsp("分红：每10份派现金0.50元") == "分红：每10份派现金0.50元"
    assert _normalize_lsjz_fhsp("每份基金份额折算0.5000份") == "拆分：每份基金份额折算0.5000份"
    assert _normalize_lsjz_fhsp("每份基金份额分拆2.0000份") == "拆分：每份基金份额分拆2.0000份"
    assert _normalize_lsjz_fhsp("每份基金份额合并0.5份") == "拆分：每份基金份额合并0.5份"
    assert _normalize_lsjz_fhsp("拆分：每份基金份额分拆2份") == "拆分：每份基金份额分拆2份"
    assert _normalize_lsjz_fhsp("不分红") == ""
    assert _normalize_lsjz_fhsp("暂不分配") == ""
    assert _normalize_lsjz_fhsp("其他特别公告") == "其他特别公告"

    # pingzhongdata 也应做同样前缀防丢失与否定词归一
    pz_js = (
        'var fS_code = "510300";'
        'var Data_netWorthTrend = ['
        '{"x": 1797264000000, "y": 4.0, "equityReturn": 0.1, "unitMoney": "每份基金份额合并0.5份"},'
        '{"x": 1797350400000, "y": 4.0, "equityReturn": 0.1, "unitMoney": "不分红"}'
        '];var Data_ACWorthTrend = [];'
    )
    pz_rows = _parse_nav_trends(pz_js, "510300", None, None)
    assert [r["fhsp"] for r in pz_rows] == ["拆分：每份基金份额合并0.5份", ""]

    # 2. _fetch_etf_nav_lsjz 端到端补齐前缀，并兼容 detect_split_factor 与 B2 路径隔离
    payload = {
        "Data": {
            "LSJZList": [
                {"FSRQ": "2026-12-15", "DWJZ": "2.3739", "LJJZ": "2.46", "JZZZL": "1.49", "FHSP": "每份派现金0.12元"},
                {"FSRQ": "2026-12-16", "DWJZ": "4.0000", "LJJZ": "4.00", "JZZZL": "0.10", "FHSP": "每份基金份额合并0.5份"},
            ]
        }
    }
    with patch("src.fetchers.market.request_with_fallback", return_value=MagicMock(json=lambda: payload)):
        lsjz_rows = _fetch_etf_nav_lsjz("510300", start_date="2026-12-01")
    assert lsjz_rows[0]["fhsp"] == "分红：每份派现金0.12元"
    assert lsjz_rows[1]["fhsp"] == "拆分：每份基金份额合并0.5份"

    # 补齐 "分红：" 后，即使大额分红伴随份额微增，detect_split_factor 也绝不误判为拆份
    is_sp, a_t, st = detect_split_factor(
        p_nav=2.4663, nav=2.3739, nav_pct=0.0149,
        p_sh=52.207e8, sh=55.0e8, p_cl=2.46, cl=2.37,
        fhsp=lsjz_rows[0]["fhsp"],
    )
    assert (is_sp, a_t, st) == (False, 1.0, "ok")

    # 补齐 "拆分：" 后，原仅含 "合并" 的 lsjz 文本可被 B2 路径检查识别为坏点
    cal_days = trading_days_between("2025-12-31", "2026-04-03")
    b2_etfs = [
        {
            "code": "510300",
            "trade_date": d,
            "close": 4.0,
            "nav": 4.0,
            "total_shares": 100e8 if d == "2025-12-31" else 40e8,
            "share_source": "sse",
            "split_factor": 1.0,
            "flow_status": "ok",
            "fhsp": lsjz_rows[1]["fhsp"] if d == "2026-04-02" else "",
        }
        for d in cal_days
    ]
    b2_hr = [
        {
            "code": "510300",
            "report_date": "2025-12-31",
            "published_at": "2026-03-31",
            "pub_date_source": "jjgg_exact",
            "entity_tier": "A_HUIJIN",
            "hold_shares": 80e8,
        }
    ]
    b2_res = compute_reduction_lower_bound_series(
        etf_daily_rows=b2_etfs,
        holdings_raw_rows=b2_hr,
        etf_meta={"510300": {"listed_date": "2012-05-28"}},
    )
    assert b2_res["2026-04-01"]["strict_replay_state"] == "READY"
    assert b2_res["2026-04-02"]["strict_replay_state"] == "NO_ANCHOR"

    # 3. etf_daily & control_etf_daily 跨源语义分桶比对（同桶零伪修订，跨桶/未知文本变更必审计）
    db = Database(tmp_path / "fhsp_bucket.db")
    day = "2026-12-18"
    with patch("src.db._now_bj_iso", return_value="2026-12-18T18:00:00+08:00"):
        db.upsert_etf_daily_rows(
            [{"trade_date": day, "code": "510300", "close": 4.0, "nav": 4.0, "fhsp": "分红：每10份派现金元"}]
        )
        db.upsert_control_etf_daily(
            [{"trade_date": day, "code": "515390", "total_shares": 1e9, "nav": 1.0, "fhsp": "拆分：每份基金份额分拆份"}]
        )

    # 同语义桶跨源措辞差异 -> 零修订，且绝不剥离库内已有的 "分红" / "拆分·折算" 关键词
    with patch("src.db._now_bj_iso", return_value="2026-12-19T08:00:00+08:00"):
        db.patch_etf_daily_rows([{"trade_date": day, "code": "510300", "fhsp": "每份派现金0.05元"}])
        db.upsert_etf_daily_rows([{"trade_date": day, "code": "510300", "close": 4.0, "fhsp": "每10份派发现金红利0.50元"}])
        db.patch_control_etf_nav([{"trade_date": day, "code": "515390", "fhsp": "每份基金份额折算0.5000份"}])
        db.upsert_control_etf_daily(
            [{"trade_date": day, "code": "515390", "total_shares": 1e9, "fhsp": "每份基金份额合并0.5份"}]
        )
        # 缺省 None 不应抹除也不应触发修订
        db.patch_control_etf_nav([{"trade_date": day, "code": "515390", "nav": 1.0, "fhsp": None}])

    assert db.count_input_revision_logs() == 0
    etf_row = db.get_etf_daily_by_date(day)[0]
    ctl_row = db.get_all_control_etf_daily()[0]
    assert etf_row["last_revised_at"] is None
    assert ctl_row["last_revised_at"] is None
    assert "分红" in etf_row["fhsp"]
    assert ("拆分" in ctl_row["fhsp"]) or ("折算" in ctl_row["fhsp"])
    assert detect_split_factor(
        p_nav=2.4663, nav=2.3739, nav_pct=0.0149,
        p_sh=52.207e8, sh=55.0e8, p_cl=2.46, cl=2.37,
        fhsp=etf_row["fhsp"],
    ) == (False, 1.0, "ok")

    # 跨桶变化（dividend -> split，split -> ""，dividend -> 不分红）与未知文本变化均必须记入修订审计
    with patch("src.db._now_bj_iso", return_value="2026-12-19T09:00:00+08:00"):
        db.patch_etf_daily_rows([{"trade_date": day, "code": "510300", "fhsp": "拆分：每份基金份额折算0.5份"}])
        db.patch_control_etf_nav([{"trade_date": day, "code": "515390", "fhsp": ""}])
        db.upsert_etf_daily_rows([{"trade_date": "2026-12-16", "code": "510300", "close": 4.0, "fhsp": "分红：每10份派现金元"}])
        db.patch_etf_daily_rows([{"trade_date": "2026-12-16", "code": "510300", "fhsp": "不分红"}])
        db.upsert_etf_daily_rows([{"trade_date": "2026-12-17", "code": "510300", "close": 4.0, "fhsp": "未知公告A"}])
        db.patch_etf_daily_rows([{"trade_date": "2026-12-17", "code": "510300", "fhsp": "未知公告B"}])

    revs = db.get_input_revision_logs()
    assert len(revs) == 4
    assert {(r["table_name"], r["record_key"], r["field_name"]) for r in revs} == {
        ("etf_daily", f"{day}:510300", "fhsp"),
        ("control_etf_daily", f"{day}:515390", "fhsp"),
        ("etf_daily", "2026-12-16:510300", "fhsp"),
        ("etf_daily", "2026-12-17:510300", "fhsp"),
    }


def test_sync_control_pool_nav_failure_preserves_fhsp_without_false_revision(tmp_path: Path) -> None:
    db = Database(tmp_path / "ctl_nav_fail.db")
    svc = SyncService(db)
    ctl_code = next(iter(svc.analyzer.control_etf_map))
    ctl_info = svc.analyzer.control_etf_map[ctl_code]
    day = "2026-12-18"

    with patch("src.db._now_bj_iso", return_value="2026-12-18T19:00:00+08:00"):
        db.upsert_control_etf_daily(
            [
                {
                    "trade_date": day,
                    "code": ctl_code,
                    "name": ctl_info.get("name"),
                    "exchange": ctl_info.get("exchange"),
                    "group_id": ctl_info.get("group"),
                    "exact_index": ctl_info.get("exact_index", ""),
                    "total_shares": 2e9,
                    "nav": 1.5,
                    "fhsp": "拆分：每份基金份额折算份",
                    "share_source": "sse" if ctl_info.get("exchange") == "SH" else "szse",
                }
            ]
        )

    # 模拟次日同步：对照池交易所份额正常返回，但对照池 NAV 抓取失败（返回 [] -> nr={}）
    svc.cfg["benchmarks"] = [b for b in svc.cfg["benchmarks"] if b["code"] == "000300"]
    bm_rows = [
        {
            "code": "000300",
            "trade_date": day,
            "name": "沪深300",
            "close": 4000.0,
            "volume": 1e10,
            "volume_unit": "sina_shares",
            "data_source": "sina_json",
        }
    ]
    share_row = {
        "trade_date": day,
        "code": ctl_code,
        "total_shares": 2e9,
        "share_source": "sse" if ctl_info.get("exchange") == "SH" else "szse",
    }
    is_sh = ctl_info.get("exchange") == "SH"
    now_run = datetime(2026, 12, 19, 10, 0, tzinfo=BEIJING_TZ)

    with (
        patch("src.sync_service._beijing_now", return_value=now_run),
        patch("src.db._now_bj_iso", return_value=now_run.isoformat()),
        patch("src.sync_service.fetch_benchmark_daily", return_value=bm_rows),
        patch("src.sync_service.fetch_all_etf_daily", return_value=[]),
        patch("src.sync_service.fetch_all_etf_nav", return_value=[]),
        patch("src.sync_service.fetch_all_tail_metrics", return_value=[]),
        patch("src.sync_service.fetch_sse_shares_for_dates", return_value=[share_row] if is_sh else []),
        patch("src.sync_service.fetch_szse_shares_range", return_value=[] if is_sh else [share_row]),
        patch("src.sync_service.fetch_szse_latest_snapshot", return_value=[]),
        patch.object(svc, "_sync_holdings_if_needed"),
        patch.object(svc, "_sync_announcements", return_value=[]),
        patch.object(svc, "_retry_failed_announcement_outbox", return_value=0),
        patch.object(svc.analyzer, "recompute_all", return_value=0),
        patch.object(svc, "_record_frozen_shadow_ledger", return_value=0),
    ):
        res = svc.run_smart_sync(force=True)
    assert res["status"] == "ok"

    ctl_rows = db.get_all_control_etf_daily()
    assert len(ctl_rows) == 1
    assert ctl_rows[0]["fhsp"] == "拆分：每份基金份额折算份"
    assert ctl_rows[0]["last_revised_at"] is None
    assert db.get_input_revision_logs(table_name="control_etf_daily") == []


def test_upsert_gross_flows_protects_exact_pub_date_from_statutory_fallback(tmp_path: Path) -> None:
    db = Database(tmp_path / "gross_flows_protect.db")
    exact_cases = [
        ("2026-03-31", "2026-04-21"),
        ("2026-06-30", "2026-07-21"),
        ("2026-09-30", "2026-10-27"),
        ("2025-12-31", "2026-01-22"),
    ]
    with patch("src.db._now_bj_iso", return_value="2026-12-18T18:00:00+08:00"):
        db.upsert_gross_flows(
            [
                {
                    "code": "510300",
                    "report_date": rd,
                    "period_creation_yi": 100.0,
                    "period_redemption_yi": 80.0,
                    "end_shares_yi": 40.0,
                    "published_at": exact_pub,
                }
                for rd, exact_pub in exact_cases
            ]
        )

    # 1. 模拟周一 JJGG HTTP 514 限频降级，gmbd 携带法定截止日或空字符串回写 -> 严禁覆写精确披露日或刷伪修订
    with patch("src.db._now_bj_iso", return_value="2026-12-21T20:00:00+08:00"):
        db.upsert_gross_flows(
            [
                {
                    "code": "510300",
                    "report_date": rd,
                    "period_creation_yi": 100.0,
                    "period_redemption_yi": 80.0,
                    "end_shares_yi": 40.0,
                    "published_at": _quarter_statutory_published_at(rd),
                }
                for rd, _ in exact_cases
            ]
        )
        db.upsert_gross_flows(
            [
                {
                    "code": "510300",
                    "report_date": "2026-09-30",
                    "period_creation_yi": 100.0,
                    "period_redemption_yi": 80.0,
                    "end_shares_yi": 40.0,
                    "published_at": "",
                }
            ]
        )

    rows_by_rd = {r["report_date"]: r for r in db.get_all_gross_flows()}
    for rd, exact_pub in exact_cases:
        assert rows_by_rd[rd]["published_at"] == exact_pub
        assert rows_by_rd[rd]["last_revised_at"] is None
    assert db.count_input_revision_logs() == 0

    # 2. 验证 /api/holdings 季末事后复核关联未被打断
    cal_days = trading_days_between("2025-12-31", "2026-09-02")
    pr = compute_reduction_bound_post_review(
        etf_daily_rows=[
            {
                "code": "510300",
                "trade_date": d,
                "close": 4.0,
                "nav": 4.0,
                "total_shares": 100e8 if d == "2025-12-31" else 40e8,
                "share_source": "sse",
                "split_factor": 1.0,
                "flow_status": "ok",
            }
            for d in cal_days
        ],
        holdings_raw_rows=[
            {
                "code": "510300",
                "report_date": "2025-12-31",
                "published_at": "2026-03-31",
                "pub_date_source": "jjgg_exact",
                "entity_tier": "A_HUIJIN",
                "hold_shares": 80e8,
            }
        ],
        gross_flows_rows=db.get_all_gross_flows(),
        holder_structure_rows=[],
        report_pub_events=[
            {"code": "510300", "event_date": "2026-06-30", "published_at": "2026-07-21", "payload": {"report_kind": "quarter"}}
        ],
        etf_meta={"510300": {"listed_date": "2012-05-28"}},
    )
    assert len(pr) == 1 and pr[0]["quarter_end"] == "2026-06-30"

    # 3. 兜底日期 -> 精确日期正常升格；非兜底精确日期 -> 另一精确日期正常纠偏；批内精确后跟兜底保持精确
    with patch("src.db._now_bj_iso", return_value="2026-12-21T21:00:00+08:00"):
        db.upsert_gross_flows(
            [
                {
                    "code": "510310",
                    "report_date": "2026-06-30",
                    "period_creation_yi": 10.0,
                    "period_redemption_yi": 8.0,
                    "end_shares_yi": 20.0,
                    "published_at": "2026-08-31",  # statutory fallback
                }
            ]
        )
    with patch("src.db._now_bj_iso", return_value="2026-12-21T22:00:00+08:00"):
        db.upsert_gross_flows(
            [
                {
                    "code": "510310",
                    "report_date": "2026-06-30",
                    "period_creation_yi": 10.0,
                    "period_redemption_yi": 8.0,
                    "end_shares_yi": 20.0,
                    "published_at": "2026-07-20",  # exact upgrade
                },
                {
                    "code": "510310",
                    "report_date": "2026-06-30",
                    "period_creation_yi": 10.0,
                    "period_redemption_yi": 8.0,
                    "end_shares_yi": 20.0,
                    "published_at": "2026-08-31",  # same-batch fallback must not clobber
                },
                {
                    "code": "510300",
                    "report_date": "2026-06-30",
                    "period_creation_yi": 100.0,
                    "period_redemption_yi": 80.0,
                    "end_shares_yi": 40.0,
                    "published_at": "2026-07-22",  # genuine exact correction
                },
            ]
        )
    by_pair = {(r["code"], r["report_date"]): r for r in db.get_all_gross_flows()}
    assert by_pair[("510310", "2026-06-30")]["published_at"] == "2026-07-20"
    assert by_pair[("510300", "2026-06-30")]["published_at"] == "2026-07-22"
    revs = db.get_input_revision_logs(table_name="etf_gross_flows")
    assert {(r["record_key"], r["old_val"], r["new_val"]) for r in revs} == {
        ("510310:2026-06-30", "2026-08-31", "2026-07-20"),
        ("510300:2026-06-30", "2026-07-21", "2026-07-22"),
    }
    # 畸形 report_date 不抛异常
    assert _statutory_published_at("bad-date-00") == "bad-date-00"
    assert _quarter_statutory_published_at("bad-date-00") == "bad-date-00"


def test_v461_tail_rev_cleanup_migration_idempotent_preserves_real_revisions_and_refreshes_cache(
    tmp_path: Path,
) -> None:
    # 0. 全新空库不置待重算标记
    fresh_db = Database(tmp_path / "fresh.db")
    assert fresh_db.needs_tail_rev_recompute() is False

    # 1. 构造含 4 类典型场景的旧库（未执行过 _v461_tail_rev_cleanup）
    db_path = tmp_path / "polluted_tail_rev.db"
    db0 = Database(db_path)
    cfg = load_watchlist()
    days = trading_days_between("2026-11-10", "2026-12-18")
    assert len(days) >= 25
    with patch("src.db._now_bj_iso", return_value="2026-12-14T20:00:00+08:00"):
        db0.upsert_benchmark_rows(
            [
                {
                    "code": bm["code"],
                    "name": bm["name"],
                    "trade_date": d,
                    "close": 4000.0,
                    "pct_chg": 0.1,
                    "volume": 1e10,
                    "amount": 1e10,
                    "volume_unit": "sina_shares",
                    "data_source": "sina_json",
                }
                for bm in cfg["benchmarks"]
                for d in days
            ]
        )
        db0.upsert_etf_daily_rows(
            [
                {
                    "code": e["code"],
                    "name": e["name"],
                    "exchange": e["exchange"],
                    "group_id": e["group"],
                    "trade_date": d,
                    "close": 4.0,
                    "pct_chg": 0.0,
                    "amount": 4e8,
                    "nav": 4.0,
                    "acc_nav": 4.0,
                    "nav_pct_chg": 0.0,
                    "total_shares": 5e10,
                    "share_source": "sse" if e["exchange"] == "SH" else "szse",
                }
                for e in cfg["etfs"]
                for d in days
            ]
        )
        ctl_etf = cfg["control_etfs"][0]
        db0.upsert_control_etf_daily(
            [
                {
                    "code": ctl_etf["code"],
                    "name": ctl_etf["name"],
                    "exchange": ctl_etf["exchange"],
                    "group_id": ctl_etf["group"],
                    "exact_index": ctl_etf.get("exact_index", "000300"),
                    "trade_date": d,
                    "total_shares": 1e9,
                    "nav": 2.0,
                    "share_source": "sse" if ctl_etf["exchange"] == "SH" else "szse",
                }
                for d in days
            ]
        )
    NationalTeamAnalyzer(db0).recompute_all()

    t_real_early = "2026-12-16T10:00:00+08:00"
    t_real_early_utc_later = "2026-12-16T02:00:05Z"  # 等价于 +08:00 的 10:00:05，字符串更小但真实时间更晚
    t_tail_late = "2026-12-19T00:17:57+08:00"
    t_real_later = "2026-12-19T09:00:00+08:00"
    t_non_tail = "2026-12-17T11:00:00+08:00"

    # 直接写入模拟历史污染状态，并删除 _v461_tail_rev_cleanup 以模拟老库升级
    with db0.connect(immediate=True) as conn:
        # Row A (2026-12-17:510300, HS300腿): 仅 tail_amount + tail_ratio 伪修订 -> 应清为 NULL
        conn.execute(
            "UPDATE etf_daily SET last_revised_at = ? WHERE trade_date = '2026-12-17' AND code = '510300'",
            (t_tail_late,),
        )
        # Row B (2026-12-17:510500): 早前两条混杂时区真修订 + 晚到 tail_ratio -> 应按真实时间序回算为 t_real_early_utc_later
        conn.execute(
            "UPDATE etf_daily SET last_revised_at = ? WHERE trade_date = '2026-12-17' AND code = '510500'",
            (t_tail_late,),
        )
        # Row C (2026-12-17:512100): 仅真 nav 修订，无 tail_* 记录 -> 原样保留 t_non_tail
        conn.execute(
            "UPDATE etf_daily SET last_revised_at = ? WHERE trade_date = '2026-12-17' AND code = '512100'",
            (t_non_tail,),
        )
        # Row D (2026-12-17:588000): tail_ratio (t_real_early) 早于真 close 修订 (t_real_later) -> 保留 t_real_later
        conn.execute(
            "UPDATE etf_daily SET last_revised_at = ? WHERE trade_date = '2026-12-17' AND code = '588000'",
            (t_real_later,),
        )
        conn.executemany(
            """
            INSERT INTO input_revision_log (observed_at, table_name, record_key, field_name, old_val, new_val, source)
            VALUES (?, 'etf_daily', ?, ?, ?, ?, 'patch_etf_daily_rows')
            """,
            [
                (t_tail_late, "2026-12-17:510300", "tail_amount", "100", "105"),
                (t_tail_late, "2026-12-17:510300", "tail_ratio", "1.0", "1.1"),
                (t_real_early, "2026-12-17:510500", "total_shares", "5e10", "5.1e10"),
                (t_real_early_utc_later, "2026-12-17:510500", "nav", "4.0", "4.01"),
                (t_tail_late, "2026-12-17:510500", "tail_ratio", "1.0", "1.2"),
                (t_non_tail, "2026-12-17:512100", "nav", "4.0", "4.01"),
                (t_real_early, "2026-12-17:588000", "tail_ratio", "1.0", "1.3"),
                (t_real_later, "2026-12-17:588000", "close", "4.0", "4.02"),
            ],
        )
        # 植入一条不可变影子台账，验证迁移绝不触碰
        conn.execute(
            """
            INSERT INTO shadow_evidence_ledger (
                trade_date, module_name, code_hash, param_hash, record_kind,
                data_ready_at, earliest_next_close, computed_at, recorded_at, published_at,
                timestamps_proven, state, side, payload_json
            ) VALUES (
                '2026-12-14', 'hs300_corroboration', 'c1', 'p1', 'historical_replay',
                NULL, '2026-12-15T15:00:00+08:00', '2026-12-15T16:00:00+08:00',
                '2026-12-15T16:00:00+08:00', '2026-12-15T16:00:00+08:00',
                0, 'ABSTAIN', NULL, '{}'
            )
            """
        )
        # 制造陈旧的 daily_logs.meta_json 缓存（has_input_revision=True）
        lg18_row = conn.execute("SELECT meta_json FROM daily_logs WHERE trade_date = '2026-12-18'").fetchone()
        stale_meta = json.loads(lg18_row["meta_json"])
        stale_meta["sidecar_evidence"]["hs300_corroboration"]["has_input_revision"] = True
        stale_meta["sidecar_evidence"]["hs300_corroboration"]["last_revised_at"] = t_tail_late
        conn.execute(
            "UPDATE daily_logs SET meta_json = ? WHERE trade_date = '2026-12-18'",
            (json.dumps(stale_meta, ensure_ascii=False),),
        )
        conn.execute("DELETE FROM app_settings WHERE key IN ('_v461_tail_rev_cleanup', '_v461_tail_rev_needs_recompute')")

    # 2. 重新打开 Database 触发一次性迁移
    db1 = Database(db_path)
    assert db1.needs_tail_rev_recompute() is True
    by_code = {r["code"]: r for r in db1.get_etf_daily_by_date("2026-12-17")}
    assert by_code["510300"]["last_revised_at"] is None
    assert by_code["510500"]["last_revised_at"] == t_real_early_utc_later
    assert by_code["512100"]["last_revised_at"] == t_non_tail
    assert by_code["588000"]["last_revised_at"] == t_real_later
    # 只追加审计表 100% 未改动
    assert db1.count_input_revision_logs() == 8
    assert db1.get_shadow_ledger_summary()["total"] == 1

    # 3. 再次打开 Database 幂等（即使再改回去也不会二次执行清理）
    db2 = Database(db_path)
    assert db2.needs_tail_rev_recompute() is True

    # 4. 局部 target_dates 重算不得清除全库待重算标记
    NationalTeamAnalyzer(db2).recompute_all(target_dates={"2026-12-18"})
    assert db2.needs_tail_rev_recompute() is True

    # 5. SyncService skip 分支自动检测标记 -> 触发一次全量重算刷新 daily_logs 并原子清除标记
    svc = SyncService(db2)
    now_sat = datetime(2026, 12, 19, 10, 0, tzinfo=BEIJING_TZ)
    bm_latest = [
        {
            "code": bm["code"],
            "name": bm["name"],
            "trade_date": "2026-12-18",
            "close": 4000.0,
            "pct_chg": 0.1,
            "volume": 1e10,
            "amount": 1e10,
            "volume_unit": "sina_shares",
            "data_source": "sina_json",
        }
        for bm in cfg["benchmarks"]
    ]
    real_recompute = svc.analyzer.recompute_all
    recompute_calls = 0

    def _counting_recompute(*args, **kwargs):
        nonlocal recompute_calls
        recompute_calls += 1
        return real_recompute(*args, **kwargs)

    with (
        patch("src.sync_service._beijing_now", return_value=now_sat),
        patch("src.sync_service.fetch_benchmark_daily", side_effect=lambda code, *a, **kw: [b for b in bm_latest if b["code"] == code]),
        patch.object(svc, "_sync_announcements", return_value=[]),
        patch.object(svc, "_retry_failed_announcement_outbox", return_value=0),
        patch.object(svc, "_sync_holdings_if_needed", return_value=(False, False, "")),
        patch.object(svc, "_record_frozen_shadow_ledger", return_value=0),
        patch.object(svc, "_dispatch_daily_alerts", return_value=[]),
        patch.object(svc, "_dispatch_health_alert", return_value=False),
        patch.object(svc, "_dispatch_maintenance_reminders", return_value=[]),
        patch.object(svc.analyzer, "recompute_all", side_effect=_counting_recompute),
    ):
        res1 = svc.run_smart_sync(trigger="open", force=False)
        res2 = svc.run_smart_sync(trigger="open", force=False)

    assert res1["status"] == "skipped"
    assert "已自动清理尾盘伪修订并重算" in res1["message"]
    assert res2["status"] == "skipped"
    assert "已自动清理尾盘伪修订并重算" not in res2["message"]
    assert recompute_calls == 1  # 仅首次命中并清除标记，二次不再重复重算
    assert db2.needs_tail_rev_recompute() is False
    refreshed_hs = db2.get_daily_log("2026-12-18")["meta"]["sidecar_evidence"]["hs300_corroboration"]
    assert refreshed_hs["has_input_revision"] is False
    assert refreshed_hs["last_revised_at"] is None

    # 6. 带 min_log_date 裁剪重算时，若 _v461_tail_rev_needs_recompute 置位，
    #    早于 min_log_date 但因含 user_note 而保留的日志也必须同步刷新 meta_json（且不复活无备注旧日志）
    with db2.connect(immediate=True) as conn:
        lg15 = json.loads(conn.execute("SELECT meta_json FROM daily_logs WHERE trade_date = '2026-12-15'").fetchone()["meta_json"])
        lg15["sidecar_evidence"]["hs300_corroboration"]["has_input_revision"] = True
        lg15["sidecar_evidence"]["hs300_corroboration"]["last_revised_at"] = t_tail_late
        conn.execute(
            "UPDATE daily_logs SET meta_json = ?, user_note = '重点留存日' WHERE trade_date = '2026-12-15'",
            (json.dumps(lg15, ensure_ascii=False),),
        )
        conn.execute(
            "INSERT OR REPLACE INTO app_settings (key, value_json, updated_at) VALUES ('_v461_tail_rev_needs_recompute', 'true', '2026-12-19 10:00:00')"
        )
    NationalTeamAnalyzer(db2).recompute_all(min_log_date="2026-12-16")
    assert db2.needs_tail_rev_recompute() is False
    assert db2.get_daily_log("2026-12-14") is None  # 无备注旧日志正常裁剪，不复活
    lg15_after = db2.get_daily_log("2026-12-15")
    assert lg15_after is not None and lg15_after["user_note"] == "重点留存日"
    hs15_after = lg15_after["meta"]["sidecar_evidence"]["hs300_corroboration"]
    assert hs15_after["has_input_revision"] is False
    assert hs15_after["last_revised_at"] is None


@pytest.mark.skipif(not HAS_PROD_DB, reason="Local data/gjdjk.db not present")
def test_monday_2026_12_21_freeze_simulation_on_prod_db_backup(tmp_path: Path) -> None:
    """在 data/gjdjk.db 只读 .backup() 临时副本上仿真周一 2026-12-21 定格，验证 2026-12-18 全 5 模块 prospective_frozen 与零伪修订."""
    tmp_db = tmp_path / "gjdjk_monday_sim.db"
    with (
        closing(sqlite3.connect(f"{PROD_DB.resolve().as_uri()}?mode=ro", uri=True)) as src_conn,
        closing(sqlite3.connect(str(tmp_db))) as dst_conn,
    ):
        src_conn.backup(dst_conn)
        dst_conn.commit()

    # 记录备份前的只追加表基线计数
    with closing(sqlite3.connect(str(tmp_db))) as conn:
        orig_ledger_cnt = conn.execute("SELECT COUNT(*) FROM shadow_evidence_ledger").fetchone()[0]
        orig_rev_cnt = conn.execute("SELECT COUNT(*) FROM input_revision_log").fetchone()[0]
        has_1218_already = (
            conn.execute(
                "SELECT COUNT(*) FROM shadow_evidence_ledger WHERE trade_date = '2026-12-18'"
            ).fetchone()[0]
            > 0
        )

    db = Database(tmp_db)
    svc = SyncService(db)
    svc.analyzer.recompute_all()

    # 1. 核验迁移与重算后的基线不变量（含实时重算 pre_cutover_baseline SHA-256）
    assert db.needs_tail_rev_recompute() is False
    baseline = db.get_pre_cutover_baseline()
    assert baseline is not None and baseline["sha256"] == EXPECTED_BASELINE_SHA256
    with db.connect() as conn:
        eff_cutover = baseline["cutover_date"]
        h = hashlib.sha256()
        for tag, sql in (
            (
                "etf",
                "SELECT trade_date, code, close, nav, total_shares, share_source, split_factor FROM etf_daily WHERE trade_date < ? ORDER BY trade_date ASC, code ASC",
            ),
            (
                "bm300",
                "SELECT trade_date, code, close, volume, volume_unit, data_source FROM benchmark_daily WHERE trade_date < ? AND code = '000300' ORDER BY trade_date ASC",
            ),
            (
                "hr",
                "SELECT code, report_date, holder_rank, holder_name, hold_shares, entity_tier, published_at, pub_date_source FROM etf_holdings_raw WHERE published_at < ? ORDER BY code ASC, report_date ASC, holder_rank ASC",
            ),
        ):
            q_rows = conn.execute(sql, (eff_cutover,)).fetchall()
            h.update(f"[{tag}:{len(q_rows)}]\n".encode("utf-8"))
            for rq in q_rows:
                h.update(json.dumps(list(rq), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                h.update(b"\n")
        assert h.hexdigest() == EXPECTED_BASELINE_SHA256
    assert db.count_input_revision_logs() == orig_rev_cnt
    assert db.get_shadow_ledger_summary()["total"] == orig_ledger_cnt

    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM etf_daily WHERE last_revised_at IS NOT NULL").fetchone()[0] == 0

    log18 = db.get_daily_log("2026-12-18")
    assert log18 is not None
    se18 = log18["meta"]["sidecar_evidence"]
    for mod in (
        "hs300_corroboration",
        "hs300_corroboration_rob",
        "hs300_corroboration_floorrob",
        "reduction_lower_bound",
    ):
        assert se18[mod]["has_input_revision"] is False
        assert se18[mod]["last_revised_at"] is None

    # 2. 仿真周一 2026-12-21 盘后写入常见噪声源：tail_ratio/tail_amount/volume、跨源 fhsp、gmbd 法定兜底日期
    mon_iso = "2026-12-21T15:02:00+08:00"
    with patch("src.db._now_bj_iso", return_value=mon_iso):
        db.patch_etf_daily_rows(
            [
                {
                    "trade_date": td,
                    "code": c,
                    "tail_amount": 9.99e7,
                    "tail_share": 0.15,
                    "tail_ratio": 1.77,
                }
                for td in ("2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18")
                for c in HS300_SIDECAR_CODES
            ]
        )
        # 跨源 volume 抖动（维持 close/pct_chg 不变）
        d18_rows = db.get_etf_daily_by_date("2026-12-18")
        db.upsert_etf_daily_rows(
            [
                {
                    "trade_date": "2026-12-18",
                    "code": r["code"],
                    "close": r["close"],
                    "pct_chg": r["pct_chg"],
                    "volume": (r["volume"] or 0.0) + 12345.0,
                }
                for r in d18_rows[:5]
            ]
        )
        # 跨源 fhsp 同语义桶噪声（lsjz 措辞回写既有分红/拆合份行，应零修订且不剥离关键词）
        with db.connect() as conn:
            div_sample = conn.execute(
                "SELECT trade_date, code, fhsp FROM etf_daily WHERE fhsp LIKE '%分红%' ORDER BY trade_date DESC LIMIT 1"
            ).fetchone()
            split_sample = conn.execute(
                "SELECT trade_date, code, fhsp FROM etf_daily WHERE fhsp LIKE '%拆分%' OR fhsp LIKE '%折算%' ORDER BY trade_date DESC LIMIT 1"
            ).fetchone()
            ctl_sample = conn.execute(
                "SELECT trade_date, code, fhsp FROM control_etf_daily WHERE COALESCE(fhsp, '') != '' ORDER BY trade_date DESC LIMIT 1"
            ).fetchone()
        if div_sample:
            db.patch_etf_daily_rows(
                [{"trade_date": div_sample["trade_date"], "code": div_sample["code"], "fhsp": "每份派发现金红利0.0500元"}]
            )
        if split_sample:
            db.patch_etf_daily_rows(
                [{"trade_date": split_sample["trade_date"], "code": split_sample["code"], "fhsp": "每份基金份额合并0.5份"}]
            )
        if ctl_sample:
            alt_ctl = "每份派现金0.05元" if "分红" in ctl_sample["fhsp"] else "每份基金份额合并0.5份"
            db.patch_control_etf_nav(
                [{"trade_date": ctl_sample["trade_date"], "code": ctl_sample["code"], "fhsp": alt_ctl}]
            )
        # 模拟东财 gmbd 在 JJGG HTTP 514 限频下以法定截止日回写
        existing_gf = db.get_all_gross_flows()
        db.upsert_gross_flows(
            [
                {
                    **g,
                    "published_at": _quarter_statutory_published_at(g["report_date"]),
                }
                for g in existing_gf
            ]
        )

    assert db.count_input_revision_logs() == orig_rev_cnt
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM etf_daily WHERE last_revised_at IS NOT NULL").fetchone()[0] == 0
        if div_sample:
            got_div = conn.execute(
                "SELECT fhsp FROM etf_daily WHERE trade_date = ? AND code = ?",
                (div_sample["trade_date"], div_sample["code"]),
            ).fetchone()["fhsp"]
            assert "分红" in got_div
        if split_sample:
            got_sp = conn.execute(
                "SELECT fhsp FROM etf_daily WHERE trade_date = ? AND code = ?",
                (split_sample["trade_date"], split_sample["code"]),
            ).fetchone()["fhsp"]
            assert ("拆分" in got_sp) or ("折算" in got_sp)

    # 3. 周一 15:05 执行前瞻定格：2026-12-18 全部 5 模块定格为 prospective_frozen，且零 revision_audit
    svc._record_frozen_shadow_ledger(now=datetime(2026, 12, 21, 15, 5, tzinfo=BEIJING_TZ))

    rows_18 = db.get_shadow_ledger_entries(start_date="2026-12-18", end_date="2026-12-18", limit=None)
    by_mod = {r["module_name"]: r for r in rows_18}
    expected_mods = {
        "hs300_corroboration",
        "hs300_corroboration_rob",
        "hs300_corroboration_floorrob",
        "reduction_lower_bound",
        "main_verdict",
    }
    assert set(by_mod.keys()) == expected_mods
    for mod in expected_mods:
        rec = by_mod[mod]
        assert rec["record_kind"] == "prospective_frozen", f"{mod} got {rec['record_kind']}"
        assert rec["timestamps_proven"] is True
        assert rec["payload"].get("has_input_revision") is False
        assert rec["payload"].get("last_revised_at") is None

    rev_audits = db.get_shadow_ledger_entries(record_kind="revision_audit", limit=None)
    assert rev_audits == []
    if not has_1218_already:
        assert db.get_shadow_ledger_summary()["total"] == orig_ledger_cnt + 5

    # 4. 确认 gmbd 限频回写后 /api/holdings 季末事后复核 2026H1 数值 100% 未受损
    pr = compute_reduction_bound_post_review(
        etf_daily_rows=db.get_all_etf_daily(),
        holdings_raw_rows=db.get_all_holdings_raw(),
        gross_flows_rows=db.get_all_gross_flows(),
        holder_structure_rows=db.get_all_holder_structure(),
        report_pub_events=db.get_aux_events("REPORT_PUB", limit=5000),
        etf_meta=get_etf_map(),
    )
    h1 = next(r for r in pr if r["quarter_end"] == "2026-06-30")
    assert h1["struct_inst_lb_yi"] == 11797.67
    assert h1["struct_direct_lb_yi"] == 13250.71
