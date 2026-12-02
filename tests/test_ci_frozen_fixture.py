"""CI 冻结真实数据夹具强实跑测试（严禁 skip，确保无大库 CI 环境也能实测完整真实引擎与接口）."""

from __future__ import annotations

import shutil
from pathlib import Path

from fastapi.testclient import TestClient

from src.analyzer import NationalTeamAnalyzer
from src.db import Database
from src.server import create_app
from src.sync_service import SyncService

FIXTURE_DB = Path(__file__).resolve().parent / "fixtures" / "backtest_fixture.db"


def test_ci_frozen_fixture_exists_and_under_2mb() -> None:
    assert FIXTURE_DB.exists(), f"Frozen real-data CI fixture missing: {FIXTURE_DB}"
    size = FIXTURE_DB.stat().st_size
    assert 50_000 < size < 2 * 1024 * 1024, f"Unexpected CI fixture size: {size} bytes"


def test_ci_frozen_fixture_end_to_end_recompute_and_api(tmp_path: Path) -> None:
    work_db_path = tmp_path / "ci_fixture_copy.db"
    shutil.copy2(FIXTURE_DB, work_db_path)

    db = Database(work_db_path)
    analyzer = NationalTeamAnalyzer(db)
    n_logs = analyzer.recompute_all()
    assert n_logs >= 35

    # 1. 零物理守恒违约校验（0 <= L <= H <= U <= S）
    with db.connect() as conn:
        bad_inv = conn.execute(
            """
            SELECT COUNT(*) FROM etf_inventory_daily i
            JOIN etf_daily d ON d.trade_date = i.trade_date AND d.code = i.code
            WHERE d.total_shares IS NOT NULL AND d.total_shares > 0
              AND (i.h_low_yi < -1e-4 OR i.h_est_yi < i.h_low_yi - 1e-4
                   OR i.h_high_yi < i.h_est_yi - 1e-4 OR i.h_high_yi > d.total_shares / 1e8 + 1e-3)
            """
        ).fetchone()[0]
    assert bad_inv == 0

    # 1.5 严格 PIT 零前视守卫：严禁 Q2(7月)/Q4(1月)季报日期泄露覆盖 H1(8月)/年报(3月)前十大或 cyrjg！
    with db.connect() as conn:
        leaked_top10 = conn.execute(
            """
            SELECT COUNT(*) FROM etf_holdings_raw
            WHERE (report_date LIKE '%-06-30' AND substr(published_at, 6, 2) = '07')
               OR (report_date LIKE '%-12-31' AND substr(published_at, 6, 2) = '01')
            """
        ).fetchone()[0]
        leaked_cyrjg = conn.execute(
            """
            SELECT COUNT(*) FROM etf_holder_structure
            WHERE (report_date LIKE '%-06-30' AND substr(published_at, 6, 2) = '07')
               OR (report_date LIKE '%-12-31' AND substr(published_at, 6, 2) = '01')
            """
        ).fetchone()[0]
    assert leaked_top10 == 0, f"PIT leakage in fixture etf_holdings_raw: {leaked_top10}"
    assert leaked_cyrjg == 0, f"PIT leakage in fixture etf_holder_structure: {leaked_cyrjg}"

    # 1.6 HALT_SPLIT 清洁守卫：严禁混入「持有停牌证券估值调整」「估值方法」「停牌股票」等非本基金停牌公告
    with db.connect() as conn:
        dirty_halt = conn.execute(
            """
            SELECT COUNT(*) FROM etf_aux_events
            WHERE event_type = 'HALT_SPLIT'
              AND (title LIKE '%估值调整%' OR title LIKE '%估值方法%' OR title LIKE '%停牌证券%' OR title LIKE '%停牌股票%')
            """
        ).fetchone()[0]
    assert dirty_halt == 0, f"Dirty valuation-adjustment HALT_SPLIT rows in fixture: {dirty_halt}"

    # 2. 官方主体事件短窗激活（2023-10-23 / 2024-02-06 / 2025-04-07 / 2025-04-08）且 2025-04-07 自由流通 R_ff 必须为正！
    for off_d in ("2023-10-23", "2024-02-06", "2025-04-07", "2025-04-08"):
        lg = db.get_daily_log(off_d)
        assert lg is not None, f"Missing landmark log {off_d}"
        meta = lg.get("meta") or {}
        assert meta.get("evidence_tier") == "OFFICIAL_CONFIRMED", f"{off_d} expected OFFICIAL_CONFIRMED, got {meta.get('evidence_tier')}"
        assert len(meta.get("official_events_active") or []) >= 1
    m407 = (db.get_daily_log("2025-04-07") or {}).get("meta") or {}
    assert m407.get("r_ff_pct") is not None and float(m407["r_ff_pct"]) > 1.0
    assert m407.get("r_ff_yi") is not None and float(m407["r_ff_yi"]) > 100.0

    # 3. 924 散户狂热反例（2024-09-30 & 2024-10-08）统一终判与证据等级均为 CONFLICT，且 2024-10-08 自由流通 R_ff 严格反号为负
    for frenzy_d in ("2024-09-30", "2024-10-08"):
        lg_f = db.get_daily_log(frenzy_d)
        assert lg_f is not None
        assert lg_f["verdict_code"] == "CONFLICT", f"{frenzy_d} top-level verdict_code expected CONFLICT, got {lg_f['verdict_code']}"
        meta_f = lg_f.get("meta") or {}
        dl_f = meta_f.get("direction_layer") or {}
        assert meta_f.get("evidence_tier") == "CONFLICT", f"{frenzy_d} expected CONFLICT, got {meta_f.get('evidence_tier')}"
        assert (meta_f.get("decision") or {}).get("alert_kind") == "conflict"
        assert len(dl_f.get("conflict_reasons") or []) >= 1
    m1008 = (db.get_daily_log("2024-10-08") or {}).get("meta") or {}
    assert m1008.get("r_ff_pct") is not None and float(m1008["r_ff_pct"]) < -0.5
    assert m1008.get("r_ff_yi") is not None and float(m1008["r_ff_yi"]) < -50.0

    # 4. 2026-08-31 后实名结构锚期：双时钟严格独立（实名锚龄 > 结构锚龄）且启用 ANCHOR_AGED
    lg_0831 = db.get_daily_log("2026-08-31")
    assert lg_0831 is not None
    m0831 = lg_0831.get("meta") or {}
    assert m0831.get("named_anchor_age_days") is not None
    assert m0831.get("struct_anchor_age_days") is not None
    assert m0831["named_anchor_age_days"] > m0831["struct_anchor_age_days"] + 100
    assert m0831.get("evidence_tier") == "ANCHOR_AGED"

    # 5. FastAPI 全接口实测（/api/status app_id, /api/dashboard 历史截断 + 公告零前视 + 池外雷达, /api/holdings 双时钟 + 季频抵消率）
    svc = SyncService(db)
    client = TestClient(create_app(db, svc))

    st = client.get("/api/status").json()
    assert st["app_id"] == "GJDJK"
    assert st["engine_revision"] == "v4.5.0"

    dash_latest = client.get("/api/dashboard?days=60").json()
    latest_wr = ((dash_latest.get("latest") or {}).get("meta") or {}).get("wave_regime") or {}
    assert latest_wr.get("regime_code") in ("BUY_WAVE", "SELL_WAVE", "NEUTRAL")
    assert "weekly_threshold_yi" in latest_wr and "confirm_10d_threshold_yi" in latest_wr and "flash_threshold_yi" in latest_wr
    assert isinstance(latest_wr.get("window_5"), dict)
    assert isinstance(latest_wr.get("window_10"), dict)
    assert isinstance(latest_wr.get("daily_event"), dict)
    radar = dash_latest.get("out_of_pool_radar") or {}
    assert radar.get("items"), "Expected non-empty out_of_pool_radar on latest fixture date"
    assert radar["items"][0]["delta_shares_yi"] is not None
    assert radar["items"][0]["rel_pct"] is not None

    dash_hist = client.get("/api/dashboard?days=60&trade_date=2025-04-08").json()
    assert dash_hist["as_of_date"] == "2025-04-08"
    assert all(pt["trade_date"] <= "2025-04-08" for pt in dash_hist["trend"])
    assert all(a["publish_date"] <= "2025-04-08" for a in (dash_hist.get("recent_announcements") or []))
    assert dash_hist["window_stats"]["d5"]["as_of_date"] == "2025-04-08"

    h = client.get("/api/holdings").json()
    assert h["named_anchor_report_date"] is not None
    assert h["struct_anchor_report_date"] is not None
    assert h["named_anchor_age_days"] is not None
    assert h["struct_anchor_age_days"] is not None
    assert h["gross_flows_summary"]["covered_etfs"] >= 20
    assert h["gross_flows_summary"]["aggregate_offset_kc"] is not None
    assert len(h["feeder_quarterly"]) >= 5, f"Expected non-empty feeder_quarterly in fixture, got {len(h['feeder_quarterly'])}"
    assert h["candidate_holders"], "Expected B_CANDIDATE holders in fixture"
    for cand in h["candidate_holders"]:
        assert cand["entity_label"] == "北京诚旸投资（诚通旗下平台·私募产品资金权属待核）"
