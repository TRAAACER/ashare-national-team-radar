"""一键构建 Win64 免安装便携版 Release 包（本地与 GitHub Actions 通用）."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import os
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.icon_gen import create_app_image
from src.release_integrity import (
    CONFIG_FILES, DOC_FILES, TAG, file_tree, seal_package, sha256_file as _sha256_file,
    web_hashes, write_verified_zip,
)


USAGE_TXT = """================================================================
  A股国家队宽基 ETF 动向监控雷达 (GJDJK {version}) · Win11 免安装便携版
================================================================

【快速上手】
1. 请先将整个压缩包完整解压到一个固定英文/中文目录（例如 D:\\GJDJK），
   切勿在压缩包预览窗口里直接双击运行！
2. 双击「GJDJK.exe」即可打开独立桌面看板（无需安装 Python）：
   - 首次运行会自动回填近 5 年（1,250 个交易日）历史行情、官方净值与沪深官方份额（耗时随数据源及网络变化）；
   - 点击右上角 × 关闭窗口即彻底退出，零后台常驻、不占内存。
3. 推荐开启每晚 22:30 自动盘后巡检（二选一）：
   - 方式 A：双击本目录的「开启晚间自动巡检.bat」；
   - 方式 B：打开 GJDJK.exe → 左侧「提醒与设置」→ 开启每日定时巡检并保存。
   （定时巡检按当时可得数据执行，次日收盘前的副核预览不能作为正式入账；若当晚关机错过，
    下次开机联网后自动补跑；仅在有核实异动或接口异常时弹大号提醒卡片。）

【个人数据与升级】
- 所有历史数据与个人复盘笔记均保存在本目录的 data\\gjdjk.db 中；
- 升级新版本时，请先退出并停掉计划任务，完整备份 data 目录后迁移整个目录，勿漏掉 WAL 文件。
- 如需自定义宽基监控池或官方事件种子，可编辑本目录的 config\\watchlist.yaml 与 config\\policy_events_seed.yaml。

【免责声明】
本工具所有数据均来自上交所、深交所及公开财经接口，模型估算仅用于数据
监测与个人复盘研究，不构成任何投资建议。

项目主页：https://github.com/TRAAACER/ashare-national-team-radar
"""


def _source_hashes() -> dict[str, str]:
    return {"src/" + name: _sha256_file(path)
            for name, path in file_tree(ROOT_DIR / "src").items() if name.endswith(".py")}


def _build_inputs() -> dict[str, str]:
    return {key: _sha256_file(ROOT_DIR / key)
            for key in ("app.py", "requirements-lock.txt", "requirements.txt", "scripts/build_release.py")
            if (ROOT_DIR / key).is_file()}


def preflight() -> str:
    """任意系统离线检查源码清单、前端、文档和运行依赖声明，不生成或运行 EXE。"""
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    from packaging.version import Version
    from src.release_check import check_resources

    if len(_build_inputs()) != 4:
        raise FileNotFoundError("缺少入口、发布脚本或依赖文件")
    web = web_hashes(ROOT_DIR / "web")
    locks = {}
    for line in (ROOT_DIR / "requirements-lock.txt").read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        item = Requirement(line)
        key = canonicalize_name(item.name)
        spec = list(item.specifier)
        if (len(spec) != 1 or spec[0].operator != "==" or "*" in spec[0].version
                or item.extras or item.marker or item.url or key in locks):
            raise ValueError(f"未锁定或重复依赖 {line}")
        locks[key] = Version(spec[0].version)
    required = {"pyinstaller", "pyinstaller-hooks-contrib", "pythonnet", "tzdata", "beautifulsoup4"}
    for line in (ROOT_DIR / "requirements.txt").read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        item = Requirement(line)
        key = canonicalize_name(item.name)
        if item.marker or item.url or item.extras:
            raise ValueError(f"无法核验依赖声明 {line}")
        required.add(key)
        if key in locks and locks[key] not in item.specifier:
            raise ValueError(f"锁定版本低于下限或超出声明范围 {line}")
    if not required <= locks.keys():
        raise ValueError(f"锁文件缺少依赖 {sorted(required - locks.keys())}")
    code = check_resources()
    return f"PREFLIGHT_OK code_hash={code} src={len(_source_hashes())} web={len(web)} locked={len(locks)}"


@contextmanager
def _publish_lock(dist: Path):
    """OS 文件锁随进程退出释放。多个本地构建不可交错发布 ZIP 和共享校验文件。"""
    with (dist / ".publish.lock").open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _publish(staged: Path, checksum: Path, dist: Path) -> Path:
    with _publish_lock(dist):
        dest = dist / staged.name
        previous = staged.parent / "previous.zip"
        if dest.exists():
            shutil.copyfile(dest, previous)
        staged.replace(dest)
        try:
            checksum.replace(dist / checksum.name)
        except OSError:
            if previous.exists():
                previous.replace(dest)
            else:
                dest.unlink()
            raise
        return dest


def _stage_release(ver: str, stage: Path, pkg_name: str) -> Path:
    # PyInstaller --noconfirm 只能清理临时目录，不能指向用户可能正在使用的便携版。
    # 临时目录保持短路径名（d/GJDJK、b），仅在打 ZIP 时使用长前缀 pkg_name，避免触碰 Win32 MAX_PATH。
    dist_dir = stage / "d"
    build_dir = stage / "b"
    pkg_dir = dist_dir / "GJDJK"
    zip_path = stage / f"{pkg_name}.zip"
    ico_path = stage / "gjdjk.ico"
    create_app_image(128).save(ico_path, format="ICO", sizes=[(i, i) for i in (16, 32, 48, 64, 128)])
    manifest = stage / "source_hashes.json"
    hashes = _source_hashes()
    inputs = _build_inputs()
    web = web_hashes(ROOT_DIR / "web")
    manifest.write_text(json.dumps(hashes, sort_keys=True), encoding="utf-8")
    required = [ROOT_DIR / "config" / f for f in CONFIG_FILES] + [ROOT_DIR / "docs" / f for f in DOC_FILES]
    for path in required:
        if not path.is_file():
            raise FileNotFoundError(path)

    required += [ROOT_DIR / "LICENSE", ROOT_DIR / "README.md"]
    expected = {p.relative_to(ROOT_DIR): _sha256_file(p) for p in required}
    pyinstaller_cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--name",
        "GJDJK",
        "--icon",
        str(ico_path),
        "--specpath", str(stage),
        "--add-data", f"{manifest};src",
        "--collect-submodules", "src",
        "--collect-data", "tzdata",
        "--add-data",
        f"{ROOT_DIR / 'web'};web",
        "--collect-data",
        "akshare",
        "--collect-all",
        "py_mini_racer",
        "--collect-all",
        "webview",
        "--collect-data",
        "certifi",
        "--hidden-import",
        "uvicorn.logging",
        "--hidden-import",
        "uvicorn.loops",
        "--hidden-import",
        "uvicorn.loops.auto",
        "--hidden-import",
        "uvicorn.protocols",
        "--hidden-import",
        "uvicorn.protocols.http",
        "--hidden-import",
        "uvicorn.protocols.http.auto",
        "--hidden-import",
        "uvicorn.protocols.websockets",
        "--hidden-import",
        "uvicorn.protocols.websockets.auto",
        "--hidden-import",
        "uvicorn.lifespan",
        "--hidden-import",
        "uvicorn.lifespan.on",
        "--hidden-import",
        "uvicorn.lifespan.off",
        "--hidden-import",
        "clr",
        "--hidden-import",
        "pythonnet",
        "--hidden-import",
        "clr_loader",
        "--exclude-module",
        "matplotlib",
        "--exclude-module",
        "scipy",
        "--exclude-module",
        "tkinter",
        "--exclude-module",
        "IPython",
        "--exclude-module",
        "notebook",
        "--exclude-module",
        "pytest",
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(build_dir),
        str(ROOT_DIR / "app.py"),
    ]

    print(f"[1/4] Building PyInstaller bundle for {ver}...")
    subprocess.run(pyinstaller_cmd, cwd=str(ROOT_DIR), check=True)
    if not (pkg_dir / "GJDJK.exe").exists():
        raise RuntimeError(f"Expected EXE not found at {pkg_dir / 'GJDJK.exe'}")

    print(f"[2/4] Assembling portable package directory {pkg_dir.name} (archive root: {pkg_name})...")

    for path in required:
        dest = pkg_dir / path.relative_to(ROOT_DIR)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)
        if path.parent == ROOT_DIR / "config":
            # 便携版同时保留只读回退副本及可编辑的外置副本。
            fallback = pkg_dir / "_internal/config" / path.name
            fallback.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, fallback)
            if _sha256_file(fallback) != expected[path.relative_to(ROOT_DIR)]:
                raise RuntimeError(f"Bundled config differs: {path}")
        if _sha256_file(dest) != expected[path.relative_to(ROOT_DIR)]:
            raise RuntimeError(f"Resource changed during build: {path}")
    if _source_hashes() != hashes or (pkg_dir / "_internal/src/source_hashes.json").read_bytes() != json.dumps(hashes, sort_keys=True).encode("utf-8"):
        raise RuntimeError("Source changed during build or bundle manifest is missing")
    if web_hashes(pkg_dir / "_internal/web") != web:
        raise RuntimeError("Missing or changed web assets in bundle")

    (pkg_dir / "开启晚间自动巡检.bat").write_text(
        '@echo off\r\nsetlocal DisableDelayedExpansion\r\nstart "" /wait "%~dp0GJDJK.exe" --enable-schedule --schedule-time 22:30\r\nexit /b %errorlevel%\r\n',
        encoding="utf-8", newline="",
    )
    (pkg_dir / "关闭自动巡检.bat").write_text(
        '@echo off\r\nsetlocal DisableDelayedExpansion\r\nstart "" /wait "%~dp0GJDJK.exe" --disable-schedule\r\nexit /b %errorlevel%\r\n',
        encoding="utf-8", newline="",
    )
    (pkg_dir / "使用说明.txt").write_text(USAGE_TXT.replace("{version}", ver), encoding="utf-8")

    paths, digests = seal_package(pkg_dir, ver, inputs)
    # 自检使用已封存的二进制和资源。
    print("[3/4] Running standalone EXE --self-test verification...")
    with tempfile.TemporaryDirectory() as td:
        marker = Path(td) / "selftest_ok.txt"
        res = subprocess.run(
            [str(pkg_dir / "GJDJK.exe"), "--self-test", "--self-test-out", str(marker)],
            cwd=str(pkg_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        detail = marker.read_text(encoding="utf-8", errors="replace").strip() if marker.exists() else ""
        if not detail:
            detail = (getattr(res, "stderr", "") or getattr(res, "stdout", "") or "").strip()
        if res.returncode != 0 or not re.fullmatch(r"SELF_TEST_OK(?: \(.+\))?", detail):
            raise RuntimeError(f"Standalone EXE self-test FAILED! exit={res.returncode} detail={detail!r}")
    print("      Standalone EXE --self-test PASSED!")

    print(f"[4/4] Creating release archive {zip_path.name}...")
    if (_build_inputs() != inputs or _source_hashes() != hashes or web_hashes(ROOT_DIR / "web") != web
            or any(_sha256_file(ROOT_DIR / key) != value for key, value in expected.items())):
        raise RuntimeError("Release inputs changed during build")
    write_verified_zip(zip_path, paths, digests)
    return zip_path


def build_release(version: str) -> Path:
    ver = version
    if not TAG.fullmatch(ver):
        raise ValueError("Expected a release tag such as v5.0.0")
    pkg_name = f"ashare-national-team-radar-{ver}-win64"
    dist_dir = ROOT_DIR / "dist"
    dist_dir.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dist_dir, prefix=".build-") as tmp:
        stage = Path(tmp)
        staged = _stage_release(ver, stage, pkg_name)
        checksum = stage / "SHA256SUMS.txt"
        checksum.write_text(f"{_sha256_file(staged)}  {staged.name}\n", encoding="utf-8", newline="\n")
        dest = _publish(staged, checksum, dist_dir)
        print(f"DONE: {dest}")
        return dest


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", default="v5.0.0", help="Release tag version, e.g. v5.0.0")
    parser.add_argument("--preflight", action="store_true", help="Check source and assets without Win64 packaging")
    args = parser.parse_args()
    print(preflight())
    if args.preflight:
        from src.release_check import check_backend
        print(f"BACKEND_OK {check_backend()}")
    else:
        if sys.platform != "win32" or sys.maxsize <= 2**32:
            parser.error("Win64 packaging requires 64-bit Windows Python. Use --preflight for offline validation.")
        build_release(args.version)
