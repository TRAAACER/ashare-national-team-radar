"""便携包离线自检，兼顾源码树和 PyInstaller 的只读内置资源路径。"""

from __future__ import annotations

from html.parser import HTMLParser
from urllib.parse import urlsplit
import re
import tempfile
from pathlib import Path

from src.config import IS_FROZEN, ROOT_DIR, WEB_DIR, load_watchlist
from src.db import Database
from src.fetchers.holdings_ann import load_policy_events_seed
from src.fetchers.market import smoke_test_mini_racer_klc
from src.maintenance import RUNBOOK_REL_PATH
from src.release_integrity import file_tree, sha256_file, verify_installed
from src.sidecar_evidence import get_sidecar_code_manifest
from src.trading_calendar import load_holiday_calendar


class _StaticAssets(HTMLParser):
    """解析真实静态资源引用，注释中的标签不计入结果。"""

    def __init__(self) -> None:
        super().__init__()
        self.assets: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in {"script", "link", "img", "source"}:
            return
        fields = dict(attrs)
        address = fields.get("href" if tag == "link" else "src")
        if address is None:
            return
        url = urlsplit(address)
        if url.scheme or url.netloc or not url.path.startswith("/static/"):
            raise ValueError(f"前端引用必须使用内置静态资源 {address!r}")
        name = url.path[len("/static/"):]
        if not re.fullmatch(r"[a-zA-Z0-9_./-]+", name) or any(part in {"", ".", ".."} for part in name.split("/")):
            raise ValueError(f"无效的前端资源路径 {address!r}")
        self.assets.add(name)


def check_resources() -> str:
    if IS_FROZEN:
        verify_installed(ROOT_DIR)
    cfg = load_watchlist()
    if len(cfg.get("etfs", [])) != 31 or len(cfg.get("control_etfs", [])) < 10:
        raise ValueError("watchlist.yaml 缺少主池或对照池 ETF")
    if len(load_policy_events_seed()) < 5:
        raise ValueError("policy_events_seed.yaml 缺少政策事件")
    holidays, meta = load_holiday_calendar()
    if not holidays or not meta.get("verified_years"):
        raise ValueError("a_share_holidays.yaml 缺少已核验休市日")
    index = WEB_DIR / "index.html"
    parser = _StaticAssets()
    parser.feed(index.read_text(encoding="utf-8"))
    parser.close()
    assets = parser.assets
    required = {
        "app.js", "client.js", "styles.css", "vendor/echarts.min.js",
        "sidecar.js", "journal.js", "holdings.js", "settings.js", "ui.js",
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
    if not IS_FROZEN:
        actual = {"src/" + name: sha256_file(path)[:16]
                  for name, path in file_tree(ROOT_DIR / "src").items() if name.endswith(".py")}
        reported = {k: v for k, v in digests.items() if k.startswith("src/")}
        if actual != reported:
            raise ValueError("源码摘要与冻结清单不一致")
    for digest in (*digests.values(), manifest["code_hash"]):
        if not re.fullmatch("[0-9a-f]{16}", digest):
            raise ValueError("便携包代码指纹格式异常")
    return manifest["code_hash"]


def check_backend() -> str:
    """离线拉起临时库、V8 和应用路由，不创建 WebView 或触发同步。"""
    import akshare  # noqa: F401
    from src.server import create_app
    from src.sync_service import SyncService

    ok, msg = smoke_test_mini_racer_klc(try_live=False)
    if not ok:
        raise RuntimeError(f"py_mini_racer self-test failed: {msg}")
    with tempfile.TemporaryDirectory() as td:
        db = Database(db_path=Path(td) / "selftest.db")
        service = SyncService(db)
        service.get_maintenance_status()
        app = create_app(db, service)
        paths = {getattr(route, "path", None) for route in app.routes}
        required = {"/", "/static", "/api/status", "/api/dashboard", "/api/holdings", "/api/shadow-ledger"}
        if not required <= paths:
            raise ValueError(f"便携版缺少 API 或静态资源挂载 {sorted(required - paths)}")
    return msg


def run_self_test() -> str:
    import webview  # noqa: F401
    manifest_id = check_resources()
    return f"SELF_TEST_OK ({check_backend()}, manifest={manifest_id})"
