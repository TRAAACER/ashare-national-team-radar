"""Failure-isolated tests of the release wrapper, without starting PyInstaller or using the network."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
import zipfile

import pytest

from scripts import build_release as release
from tests.e2e import cdp_client


def test_cdp_browser_override(tmp_path, monkeypatch):
    browser = tmp_path / "browser"
    monkeypatch.setenv("EDGE_PATH", str(browser))
    with pytest.raises(FileNotFoundError, match="EDGE_PATH"):
        cdp_client.find_edge_executable()
    browser.touch()
    assert cdp_client.find_edge_executable() == browser


@pytest.mark.parametrize("tag", ("", "v4.6.1/../../outside", "v4.6.1\nbad", "v4.6.1+x", "v4.6.1;exit"))
def test_build_rejects_malformed_tag_before_build(tmp_path, monkeypatch, tag):
    monkeypatch.setattr(release, "ROOT_DIR", tmp_path)
    with pytest.raises(ValueError):
        release.build_release(tag)
    assert not list(tmp_path.iterdir())


@pytest.fixture
def tree(tmp_path, monkeypatch):
    for name in (*("config/" + f for f in release.CONFIG_FILES), *("docs/" + f for f in release.DOC_FILES),
                 "src/analyzer.py", "src/analysis_inputs.py", "src/fetchers/shares.py",
                 "web/index.html", "web/client.js", "LICENSE", "README.md"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
    monkeypatch.setattr(release, "ROOT_DIR", tmp_path)
    previous = tmp_path / "dist/GJDJK/data/gjdjk.db"
    previous.parent.mkdir(parents=True)
    previous.write_bytes(b"private")
    old = tmp_path / "dist/ashare-national-team-radar-v4.6.1-win64.zip"
    old.write_bytes(b"previous archive")

    def mock_run(args, **kwargs):
        if "--self-test" in args:
            base = Path(kwargs["cwd"])
            assert (base / "docs/AGENT_MAINTENANCE_RUNBOOK.md").is_file()
            (base / "data").mkdir()
            (base / "data/gjdjk.db").write_bytes(b"test-only")
            if not (tmp_path / "fail").exists():
                Path(args[-1]).write_text("SELF_TEST_OK", encoding="utf-8")
            return SimpleNamespace(returncode=0)
        out = Path(args[args.index("--distpath") + 1]) / "GJDJK"
        assert out != previous.parents[1]
        (out / "_internal/src").mkdir(parents=True)
        (out / "GJDJK.exe").touch()
        source = next(Path(a.split(";")[0]) for a in args if a.endswith("source_hashes.json;src"))
        shutil.copy2(source, out / "_internal/src")
        shutil.copytree(tmp_path / "web", out / "_internal/web")
        if (tmp_path / "omit_js").exists():
            (out / "_internal/web/client.js").unlink()

    monkeypatch.setattr(release.subprocess, "run", mock_run)
    return old, previous


def test_build_has_hashes_docs_no_data_and_preserves_installed_copy(tree):
    old, previous = tree
    archive = release.build_release("v4.6.1")
    assert previous.read_bytes() == b"private"
    assert archive == old
    raw_sums = (archive.parent / "SHA256SUMS.txt").read_bytes()
    # 必须为纯 LF，避免 Windows 构建产物在 ubuntu-latest `sha256sum --check` 时因末尾 \r 失败
    assert raw_sums == f"{sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n".encode("utf-8")
    with zipfile.ZipFile(archive) as zf:
        assert not any("/data/" in name for name in zf.namelist())
        manifest = json.loads(zf.read(archive.stem + "/_internal/src/source_hashes.json"))
        assert manifest == release._source_hashes()
        assert "src/fetchers/shares.py" in manifest
        assert archive.stem + "/docs/PROSPECTIVE_EVAL_PROTOCOL.md" in zf.namelist()
        assert archive.stem + "/config/a_share_holidays.yaml" in zf.namelist()
        usage_txt = zf.read(archive.stem + "/使用说明.txt").decode("utf-8")
        assert "(GJDJK v4.6.1)" in usage_txt and "{version}" not in usage_txt


@pytest.mark.parametrize("failure", ("fail", "omit_js"))
def test_build_failure_preserves_previous_files(tmp_path, tree, failure):
    old, previous = tree
    (tmp_path / failure).touch()
    with pytest.raises((RuntimeError, FileNotFoundError)):
        release.build_release("v4.6.1")
    assert old.read_bytes() == b"previous archive"
    assert previous.read_bytes() == b"private"
    assert not list(old.parent.glob(".build-*"))


def test_frozen_manifest_matches_source_hashes(tmp_path, monkeypatch):
    import src.sidecar_evidence as evidence

    baseline = evidence.get_sidecar_code_manifest()
    (tmp_path / "src").mkdir()
    (tmp_path / "src/source_hashes.json").write_text(json.dumps(release._source_hashes()), encoding="utf-8")
    monkeypatch.setattr(evidence, "IS_FROZEN", True)
    monkeypatch.setattr(evidence, "BUNDLE_DIR", tmp_path)
    assert evidence.get_sidecar_code_manifest() == baseline


def test_no_offline_writer_can_target_a_protected_snapshot(tmp_path, monkeypatch):
    from scripts import offline_paths
    from scripts.build_ci_fixture import build_fixture
    from scripts.parse_quarterly_reports_pdf import save_rows_to_db

    protected = tmp_path / "frozen.db"
    protected.write_bytes(b"archive")
    monkeypatch.setattr(offline_paths, "PROTECTED_PATHS", (protected,))
    alias = tmp_path / "alias.db"
    alias.hardlink_to(protected)
    for path in (protected, alias, Path(str(protected) + "-wal")):
        with pytest.raises(ValueError):
            save_rows_to_db(path, [], [{"code": "510300", "report_date": "2024-12-31"}], 2024, 2025)
        with pytest.raises(ValueError):
            build_fixture(protected, path)
    existing = tmp_path / "existing.db"
    existing.write_bytes(b"x")
    with pytest.raises(FileExistsError):
        build_fixture(protected, existing)
    assert protected.read_bytes() == b"archive"


def test_work_fixture_is_reopenable_without_touching_the_source(tmp_path):
    import sqlite3
    from contextlib import closing
    from scripts.build_ci_fixture import build_fixture
    from src.db import Database

    source = tmp_path / "input.db"
    with Database(source).connect() as db:
        db.execute("INSERT INTO benchmark_daily(trade_date,code,name,close) VALUES ('2024-02-02','000300','test',1234)")
    original = sha256(source.read_bytes()).hexdigest()
    output = tmp_path / "output.db"
    assert build_fixture(source, output) < 2 * 1024 * 1024
    with closing(sqlite3.connect(output)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger'").fetchone()[0] >= 4
    with Database(output).connect() as db:
        assert db.execute("SELECT close FROM benchmark_daily").fetchone()[0] == 1234
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='idx_benchmark_code_date'").fetchone()
    assert sha256(source.read_bytes()).hexdigest() == original


def test_refactor_differ_detects_missing_keys_and_exact_values():
    from scripts.verify_refactor import changed

    changes = list(changed({"a": [1.0, 0], "b": None}, {"a": [1.0000000001, 0]}))
    assert changes == [("a[0]", "1.0", "1.0000000001"), ("b", "null", "<absent>")]


def test_build_uses_short_staging_subdir_and_long_zip_root(tmp_path, tree, monkeypatch):
    old, _ = tree
    seen_cwds: list[Path] = []
    real_mock = release.subprocess.run

    def spy_run(args, **kwargs):
        if "--self-test" in args:
            seen_cwds.append(Path(kwargs["cwd"]))
        return real_mock(args, **kwargs)

    monkeypatch.setattr(release.subprocess, "run", spy_run)
    archive = release.build_release("v4.6.1")
    assert len(seen_cwds) == 1
    # 临时磁盘目录应保持短名 d/GJDJK，避免叠加长包名触碰 Win32 MAX_PATH
    assert seen_cwds[0].name == "GJDJK"
    assert seen_cwds[0].parent.name == "d"
    assert "ashare-national-team-radar" not in str(seen_cwds[0])
    # ZIP 内部归档根路径仍保持完整发布包名
    with zipfile.ZipFile(archive) as zf:
        assert all(name.startswith(f"{archive.stem}/") for name in zf.namelist())
        assert f"{archive.stem}/GJDJK.exe" in zf.namelist()
    assert archive == old


def test_build_surfaces_self_test_failure_detail(tmp_path, tree, monkeypatch):
    real_mock = release.subprocess.run

    def failing_selftest(args, **kwargs):
        if "--self-test" in args:
            Path(args[-1]).write_text("SELF_TEST_FAILED: broken bundle\n", encoding="utf-8")
            return SimpleNamespace(returncode=1)
        return real_mock(args, **kwargs)

    monkeypatch.setattr(release.subprocess, "run", failing_selftest)
    with pytest.raises(RuntimeError, match="SELF_TEST_FAILED: broken bundle"):
        release.build_release("v4.6.1")


def test_release_workflow_publish_is_idempotent(tmp_path):
    import os
    import subprocess
    import yaml

    wf_path = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "release.yml"
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    publish_steps = wf["jobs"]["publish"]["steps"]
    script = next(s["run"] for s in publish_steps if "run" in s and "gh release" in s["run"])
    assert 'gh release view "$RELEASE_TAG"' in script
    assert 'gh release upload "$RELEASE_TAG"' in script
    assert "--clobber" in script
    assert 'gh release create "$RELEASE_TAG"' in script

    # 若本机具备 bash + sha256sum（Linux CI 或 Win11 Git Bash），真实执行 publish 脚本两条分支并验证 LF SHA256SUMS.txt
    import sys

    if sys.platform == "win32":
        git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
        bash = str(git_bash) if git_bash.is_file() and Path(r"C:\Program Files\Git\usr\bin\sha256sum.exe").is_file() else None
    else:
        bash = shutil.which("bash") if shutil.which("sha256sum") else None
    if bash:
        dist_dir = tmp_path / "dist"
        bin_dir = tmp_path / "bin"
        dist_dir.mkdir()
        bin_dir.mkdir()
        zip_file = dist_dir / "ashare-national-team-radar-v4.6.1-win64.zip"
        zip_file.write_bytes(b"zip-payload")
        (dist_dir / "SHA256SUMS.txt").write_text(
            f"{sha256(zip_file.read_bytes()).hexdigest()}  {zip_file.name}\n",
            encoding="utf-8",
            newline="\n",
        )
        gh_log = tmp_path / "gh.log"
        gh_stub = bin_dir / "gh"
        gh_stub.write_text(
            "#!/usr/bin/env bash\n"
            f'echo "$*" >> "{gh_log.as_posix()}"\n'
            'if [ "$1" = "api" ]; then echo "deadbeef"; exit 0; fi\n'
            'if [ "$1" = "release" ] && [ "$2" = "view" ]; then exit "${MOCK_VIEW_EXIT:-0}"; fi\n'
            "exit 0\n",
            encoding="utf-8",
            newline="\n",
        )
        gh_stub.chmod(0o755)
        env = os.environ.copy()
        extra_paths = [str(bin_dir)]
        if Path(r"C:\Program Files\Git\usr\bin").is_dir():
            extra_paths.append(r"C:\Program Files\Git\usr\bin")
        env["PATH"] = os.pathsep.join(extra_paths + [env.get("PATH", "")])
        env.update(
            RELEASE_TAG="v4.6.1",
            GITHUB_REPOSITORY="TRAAACER/ashare-national-team-radar",
            GITHUB_SHA="deadbeef",
        )
        for view_exit, expected_cmd in ((0, "release upload v4.6.1"), (1, "release create v4.6.1")):
            gh_log.write_text("", encoding="utf-8")
            env["MOCK_VIEW_EXIT"] = str(view_exit)
            res = subprocess.run(
                [bash, "-eo", "pipefail", "-c", script],
                cwd=str(dist_dir),
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert res.returncode == 0, res.stderr
            calls = gh_log.read_text(encoding="utf-8")
            assert expected_cmd in calls
