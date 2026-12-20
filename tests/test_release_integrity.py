"""跨平台发布门禁。目录均来自 tmp_path，不依赖生产库及 Windows。"""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from scripts import build_release as release
from src.release_check import _StaticAssets
from src.release_integrity import (
    BUNDLE_MANIFEST, CONFIG_FILES, SOURCE_MANIFEST, file_tree, seal_package,
    verify_installed, web_hashes, write_verified_zip,
)


def _write(path: Path, data: bytes = b"stub") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


@pytest.fixture()
def stage(tmp_path):
    root = tmp_path / "便携 软件!"
    for name in ("GJDJK.exe", SOURCE_MANIFEST, "_internal/web/index.html", "_internal/web/ui.js",
                 *(f"_internal/config/{n}" for n in CONFIG_FILES), "config/watchlist.yaml"):
        _write(root / name)
    return root


def test_sealed_archive_keeps_immutable_inputs_and_excludes_runtime_data(tmp_path, stage):
    _write(stage / "data/gjdjk.db")
    _write(stage / "logs/app.log")
    paths, digests = seal_package(stage, "v4.6.2", {"app.py": "a" * 64})
    _write(stage / "data/post-self-test.db")
    target = tmp_path / "v4.6.2.zip"
    write_verified_zip(target, paths, digests)
    with ZipFile(target) as z:
        assert z.testzip() is None
        assert {name.removeprefix("v4.6.2/") for name in z.namelist()} == set(paths)
        assert not any("/data/" in n or "/logs/" in n for n in z.namelist())
        index = json.loads(z.read("v4.6.2/" + BUNDLE_MANIFEST))
        assert index["inputs"]["app.py"] == "a" * 64
        assert index["files"]["_internal/web/ui.js"] == sha256(b"stub").hexdigest()
    (stage / "config/watchlist.yaml").write_bytes(b"edited by user")
    verify_installed(stage)


@pytest.mark.parametrize("modified", ["GJDJK.exe", SOURCE_MANIFEST, "_internal/web/ui.js",
                                      "_internal/config/watchlist.yaml"])
def test_changed_file_rejected_after_staging_and_at_selftest(stage, tmp_path, modified):
    paths, digests = seal_package(stage, "v4.6.2", {})
    (stage / modified).write_bytes(b"changed")
    with pytest.raises(ValueError, match="发生变化"):
        verify_installed(stage)
    with pytest.raises(ValueError, match="ZIP 内容"):
        write_verified_zip(tmp_path / "staged.zip", paths, digests)


def test_manifest_may_not_reference_outside_root(stage):
    seal_package(stage, "v4.6.2", {})
    path = stage / BUNDLE_MANIFEST
    index = json.loads(path.read_bytes())
    index["files"]["_internal/../../unrelated"] = "0" * 64
    path.write_text(json.dumps(index), encoding="utf-8")
    with pytest.raises(ValueError, match="路径无效"):
        verify_installed(stage)


@pytest.mark.parametrize("stray", [".env.local", "backup.db-wal", "tmp.sqlite3", "alert_123.json", "dump.txt"])
def test_rejects_private_or_unexpected_static_files(tmp_path, stray):
    _write(tmp_path / "web" / stray)
    with pytest.raises(ValueError):
        web_hashes(tmp_path / "web")


def test_immutable_root_file_scan_refuses_link(tmp_path):
    outside = tmp_path / "external"
    outside.mkdir()
    source = tmp_path / "src"
    source.mkdir()
    try:
        (source / "alias").symlink_to(outside, target_is_directory=True)
    except OSError:
        # Some Windows hosts lack the OS privilege to create links.
        return
    with pytest.raises(ValueError, match="链接"):
        file_tree(source)


def test_html_parser_ignores_commented_out_scripts():
    parser = _StaticAssets()
    parser.feed("""<!-- <script src="/static/ghost.js"></script> -->
                   <script defer src = '/static/entry.js?ver=42'></script>""")
    assert parser.assets == {"entry.js"}
    with pytest.raises(ValueError):
        parser.feed('<script src="/static/../other.js"></script>')


def test_checksum_replacement_failure_rolls_back_archive(tmp_path, monkeypatch):
    stage = tmp_path / "stage"
    dist = tmp_path / "dist"
    for folder in (stage, dist):
        _write(folder / "release.zip", folder.name.encode())
        _write(folder / "SHA256SUMS.txt", folder.name.encode())
    original = Path.replace

    def replace(self, target):
        if self.name == "SHA256SUMS.txt":
            raise PermissionError("busy")
        return original(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    with pytest.raises(PermissionError, match="busy"):
        release._publish(stage / "release.zip", stage / "SHA256SUMS.txt", dist)
    assert (dist / "release.zip").read_bytes() == b"dist"
    assert (dist / "SHA256SUMS.txt").read_bytes() == b"dist"


def test_preflight_checks_whole_source_and_lock(tmp_path, monkeypatch):
    assert "PREFLIGHT_OK" in release.preflight()
    assert "src/release_integrity.py" in release._source_hashes()
    for name in ["app.py", "web/index.html", "scripts/build_release.py"]:
        _write(tmp_path / name)
    _write(tmp_path / "requirements.txt", b"example>=2.2\n")
    _write(tmp_path / "requirements-lock.txt", b"example==2.1\n")
    monkeypatch.setattr(release, "ROOT_DIR", tmp_path)
    with pytest.raises(ValueError, match="低于下限"):
        release.preflight()


def test_verify_installed_allows_runtime_data_logs_edited_config_and_verified_txt(stage):
    seal_package(stage, "v5.0.0", {})
    _write(stage / "data/gjdjk.db")
    _write(stage / "logs/app.log")
    _write(stage / "config/watchlist.yaml", b"user-edited")
    _write(stage / "verified.txt", b"SELF_TEST_OK")
    verify_installed(stage)


@pytest.mark.parametrize(
    ("rel_path", "err_match"),
    [
        ("_internal/extra.txt", "未声明"),
        ("_internal/extra.db", "不可发布|未声明"),
        ("stray.db", "未隔离"),
        ("config/.env", "不可发布"),
    ],
)
def test_verify_installed_rejects_undeclared_internal_and_private_files(stage, rel_path, err_match):
    seal_package(stage, "v5.0.0", {})
    _write(stage / rel_path)
    with pytest.raises(ValueError, match=err_match):
        verify_installed(stage)
