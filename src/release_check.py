"""便携包离线自检，兼顾源码树和 PyInstaller 的只读内置资源路径。"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

from src.config import ROOT_DIR, WEB_DIR, load_watchlist
from src.db import Database
from src.fetchers.holdings_ann import load_policy_events_seed
from src.fetchers.market import smoke_test_mini_racer_klc
from src.maintenance import RUNBOOK_REL_PATH
from src.sidecar_evidence import get_sidecar_code_manifest
from src.trading_calendar import load_holiday_calendar


def check_resources() -> str:
    cfg = load_watchlist()
    if len(cfg.get("etfs", [])) != 31 or len(cfg.get("control_etfs", [])) < 10:
        raise ValueError("watchlist.yaml 缺少主池或对照池 ETF")
    if len(load_policy_events_seed()) < 5:
        raise ValueError("policy_events_seed.yaml 缺少政策事件")
    holidays, meta = load_holiday_calendar()
    if not holidays or not meta.get("verified_years"):
        raise ValueError("a_share_holidays.yaml 缺少已核验休市日")
    index = WEB_DIR / "index.html"
    assets = set(re.findall(
        r"""(?:src|href)=["']/static/([a-zA-Z0-9_./-]+)""",
        index.read_text(encoding="utf-8"),
    ))
    required = {
        "app.js", "client.js", "styles.css", "vendor/echarts.min.js",
        "sidecar.js", "journal.js", "holdings.js", "settings.js",
    }
    if not required.issubset(assets):
        raise ValueError(f"index.html 未引用必要资源 {sorted(required - assets)}")
    files = [
        ROOT_DIR / RUNBOOK_REL_PATH,
        ROOT_DIR / "docs/PROSPECTIVE_EVAL_PROTOCOL.md",
        index,
        *(WEB_DIR / filename for filename in sorted(assets)),
    ]
    for file in files:
        minimum = 500_000 if file.name == "echarts.min.js" else 0
        if not file.is_file() or file.stat().st_size <= minimum:
            raise FileNotFoundError(f"便携包资源缺失或为空 {file}")
    manifest = get_sidecar_code_manifest()
    digests = manifest["files"]
    if not {"src/sync_runtime.py", "src/maintenance.py", "src/release_check.py"}.issubset(digests):
        raise ValueError("便携包代码指纹缺少模块")
    for digest in (*digests.values(), manifest["code_hash"]):
        if not re.fullmatch("[0-9a-f]{16}", digest):
            raise ValueError("便携包代码指纹格式异常")
    return manifest["code_hash"]


def run_self_test() -> str:
    import akshare  # noqa: F401
    import webview  # noqa: F401
    from src.server import create_app
    from src.sync_service import SyncService

    manifest_id = check_resources()
    ok, msg = smoke_test_mini_racer_klc(try_live=False)
    if not ok:
        raise RuntimeError(f"py_mini_racer self-test failed: {msg}")
    with tempfile.TemporaryDirectory() as td:
        db = Database(db_path=Path(td) / "selftest.db")
        service = SyncService(db)
        service.get_maintenance_status()
        create_app(db, service)
    return f"SELF_TEST_OK ({msg}, manifest={manifest_id})"
