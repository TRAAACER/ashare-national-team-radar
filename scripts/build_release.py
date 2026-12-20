"""一键构建 Win64 免安装便携版 Release 包（本地与 GitHub Actions 通用）."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.icon_gen import create_app_image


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


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


CONFIG_FILES = ("watchlist.yaml", "policy_events_seed.yaml", "a_share_holidays.yaml")
DOC_FILES = ("PROSPECTIVE_EVAL_PROTOCOL.md", "AGENT_MAINTENANCE_RUNBOOK.md")


def _source_hashes() -> dict[str, str]:
    return {p.relative_to(ROOT_DIR).as_posix(): _sha256_file(p)
            for p in sorted((ROOT_DIR / "src").rglob("*.py"))}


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
    manifest.write_text(json.dumps(hashes, sort_keys=True), encoding="utf-8")
    required = [ROOT_DIR / "config" / f for f in CONFIG_FILES] + [ROOT_DIR / "docs" / f for f in DOC_FILES]
    for path in required:
        if not path.is_file():
            raise FileNotFoundError(path)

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
        *[arg for name in CONFIG_FILES for arg in ("--add-data", f"{ROOT_DIR / 'config' / name};config")],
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

    for path in required + [ROOT_DIR / "LICENSE", ROOT_DIR / "README.md"]:
        dest = pkg_dir / path.relative_to(ROOT_DIR)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)
    if _source_hashes() != hashes or (pkg_dir / "_internal/src/source_hashes.json").read_bytes() != manifest.read_bytes():
        raise RuntimeError("Source changed during build or bundle manifest is missing")
    for path in (ROOT_DIR / "web").rglob("*"):
        if path.is_file() and (pkg_dir / "_internal" / path.relative_to(ROOT_DIR)).read_bytes() != path.read_bytes():
            raise RuntimeError(f"Web asset differs: {path}")

    (pkg_dir / "开启晚间自动巡检.bat").write_text(
        '@echo off\r\nstart "" "%~dp0GJDJK.exe" --enable-schedule --schedule-time 22:30\r\n',
        encoding="utf-8", newline="",
    )
    (pkg_dir / "关闭自动巡检.bat").write_text(
        '@echo off\r\nstart "" "%~dp0GJDJK.exe" --disable-schedule\r\n',
        encoding="utf-8", newline="",
    )
    (pkg_dir / "使用说明.txt").write_text(USAGE_TXT.replace("{version}", ver), encoding="utf-8")

    # 3. 实机冒烟测试独立 EXE（绝不发坏包！）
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
        if res.returncode != 0 or not detail.startswith("SELF_TEST_OK"):
            raise RuntimeError(f"Standalone EXE self-test FAILED! exit={res.returncode} detail={detail!r}")
    print("      Standalone EXE --self-test PASSED!")

    print(f"[4/4] Creating release archive {zip_path.name}...")
    with zipfile.ZipFile(zip_path, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in sorted(pkg_dir.rglob("*")):
            relative = path.relative_to(pkg_dir)
            if relative.parts[0].lower() in {"data", "logs"} or not path.is_file():
                continue
            if path.is_symlink() or path.name.lower().endswith((".db", ".db-shm", ".db-wal", ".db-journal", ".env")):
                raise RuntimeError(f"Unexpected runtime file: {relative}")
            zf.write(path, f"{pkg_name}/{relative.as_posix()}")
    return zip_path


def build_release(version: str) -> Path:
    ver = version.strip()
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9]+(?:[.-][A-Za-z0-9]+)*)?", ver):
        raise ValueError("Expected a release tag such as v4.6.2")
    pkg_name = f"ashare-national-team-radar-{ver}-win64"
    dist_dir = ROOT_DIR / "dist"
    dist_dir.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dist_dir, prefix=".build-") as tmp:
        stage = Path(tmp)
        staged = _stage_release(ver, stage, pkg_name)
        checksum = stage / "SHA256SUMS.txt"
        checksum.write_text(f"{_sha256_file(staged)}  {staged.name}\n", encoding="utf-8", newline="\n")
        dest = dist_dir / staged.name
        staged.replace(dest)
        checksum.replace(dist_dir / checksum.name)
        print(f"DONE: {dest}")
        return dest


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", default="v4.6.2", help="Release tag version, e.g. v4.6.2")
    args = parser.parse_args()
    build_release(args.version)
