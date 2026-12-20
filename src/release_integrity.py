"""只在构建和显式自检时核验文件。业务 code_hash 仍使用原有 source_hashes.json。"""

from __future__ import annotations

from hashlib import file_digest
import json
from pathlib import Path
import re
from zipfile import ZipFile

BUNDLE_MANIFEST = "release_manifest.json"
SOURCE_MANIFEST = "_internal/src/source_hashes.json"
CONFIG_FILES = ("watchlist.yaml", "policy_events_seed.yaml", "a_share_holidays.yaml")
DOC_FILES = ("PROSPECTIVE_EVAL_PROTOCOL.md", "AGENT_MAINTENANCE_RUNBOOK.md")
TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9]+(?:[.-][A-Za-z0-9]+)*)?")
_PRIVATE = re.compile(r"(?:\.(?:sqlite3?|db)(?:-wal|-shm|-journal)?$|^\.env(?:\.|$)|\.env$|^alert_.*\.json$)", re.I)
_ALLOWED_ROOTS = {
    "_internal", "config", "docs", "README.md", "LICENSE", "使用说明.txt",
    "GJDJK.exe", "开启晚间自动巡检.bat", "关闭自动巡检.bat",
}


def sha256_file(path: Path) -> str:
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest()


def _ordinary(path: Path) -> None:
    if path.is_symlink() or path.is_junction():
        raise ValueError(f"打包路径不能含链接或目录联接 {path}")


def file_tree(root: Path, *, stage: bool = False) -> dict[str, Path]:
    """只遍历普通文件，防止 Junction 穿出暂存目录及 Windows 大小写覆盖。"""
    paths = {}
    names = set()

    def visit(folder: Path) -> None:
        _ordinary(folder)
        for p in sorted(folder.iterdir()):
            if stage and folder == root and p.name in {"data", "logs", BUNDLE_MANIFEST}:
                continue
            if stage and folder == root and p.name not in _ALLOWED_ROOTS:
                raise ValueError(f"便携包暂存目录出现未声明的文件 {p.name}")
            _ordinary(p)
            name = p.relative_to(root).as_posix()
            if name.casefold() in names or "\\" in name or ":" in name or p.name.endswith((" ", ".")):
                raise ValueError(f"Windows 路径冲突 {name}")
            names.add(name.casefold())
            if _PRIVATE.search(p.name):
                raise ValueError(f"不可发布运行时文件 {name}")
            if p.is_dir():
                if p.name != "__pycache__" or stage or root.name != "src":
                    visit(p)
            elif p.is_file():
                paths[name] = p
            else:
                raise ValueError(f"不支持的文件类型 {name}")

    visit(root)
    return paths


def web_hashes(root: Path) -> dict[str, str]:
    result = {}
    for name, path in file_tree(root).items():
        if path.suffix.lower() not in {
            ".html", ".css", ".js", ".svg", ".ico", ".woff", ".woff2", ".png", ".webp", ".jpg", ".jpeg",
        } or not path.stat().st_size:
            raise ValueError(f"意外或空的前端资源 {name}")
        result[name] = sha256_file(path)
    return result


def verify_installed(root: Path) -> None:
    """确认已解压的内置资源与发布清单相符。用户配置和运行时数据不作为只读文件。"""
    path = root / BUNDLE_MANIFEST
    _ordinary(path)
    record = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(record, dict) or record.get("schema") != 1
            or not TAG.fullmatch(str(record.get("version", "")))
            or not isinstance(record.get("files"), dict)):
        raise ValueError("便携版完整性清单格式有误")
    files = record["files"]
    required = {SOURCE_MANIFEST, "GJDJK.exe", "_internal/web/index.html",
                *(f"_internal/config/{name}" for name in CONFIG_FILES)}
    if not required <= files.keys():
        raise ValueError("便携版清单缺少核心文件")
    for name, digest in files.items():
        # 清单内容不能指定任意本地路径。内置文件逐项核对，外置副本可供用户编辑。
        parts = name.split("/")
        if (not all(part and not part.endswith((" ", ".")) and "\\" not in part and ":" not in part for part in parts)
                or parts[0] not in _ALLOWED_ROOTS):
            raise ValueError(f"便携包路径无效 {name}")
        if parts[0] == "config":
            continue
        file = root
        for part in parts:
            file /= part
            _ordinary(file)
        if not file.is_file() or sha256_file(file) != digest:
            raise ValueError(f"便携包文件缺失或发生变化 {name}")
    for rel_name in file_tree(root / "_internal"):
        manifest_key = f"_internal/{rel_name}"
        if manifest_key not in files:
            raise ValueError(f"便携包内置目录出现未声明的文件 {manifest_key}")
    for p in sorted(root.iterdir()):
        if p.name in {"data", "logs"}:
            continue
        _ordinary(p)
        if _PRIVATE.search(p.name):
            raise ValueError(f"便携包目录出现未隔离的私有或数据库文件 {p.name}")
        if p.name in {"config", "docs"} and p.is_dir():
            file_tree(p)


def seal_package(pkg: Path, version: str, inputs: dict[str, str]) -> tuple[dict[str, Path], dict[str, str]]:
    """记录自检前的待发文件快照，运行中产生的任何额外文件均不得打包。"""
    if not TAG.fullmatch(version):
        raise ValueError("invalid version")
    paths = file_tree(pkg, stage=True)
    hashes = {name: sha256_file(path) for name, path in paths.items()}
    manifest = pkg / BUNDLE_MANIFEST
    with manifest.open("x", encoding="utf-8", newline="\n") as f:
        json.dump({"schema": 1, "version": version, "files": hashes, "inputs": inputs},
                  f, sort_keys=True, indent=2, ensure_ascii=False)
    paths[BUNDLE_MANIFEST] = manifest
    hashes[BUNDLE_MANIFEST] = sha256_file(manifest)
    return paths, hashes


def write_verified_zip(destination: Path, paths: dict[str, Path], hashes: dict[str, str]) -> None:
    import zipfile

    prefix = destination.stem + "/"
    with ZipFile(destination, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for name, path in sorted(paths.items()):
            _ordinary(path)
            archive.write(path, prefix + name)
    with ZipFile(destination) as archive:
        if sorted(archive.namelist()) != sorted(prefix + name for name in hashes):
            raise ValueError("ZIP 文件清单有差异")
        for name, digest in hashes.items():
            with archive.open(prefix + name) as member:
                if file_digest(member, "sha256").hexdigest() != digest:
                    raise ValueError(f"ZIP 内容与自检快照不一致 {name}")
