"""禁止离线写入脚本把随附快照或运行库当作工作副本。"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROTECTED_PATHS = (ROOT / "data/gjdjk.db", ROOT / "data/backtest_5y.db",
                   ROOT / "tests/fixtures/backtest_fixture.db")


def require_work_db(target: str | Path, *, existing: bool = False) -> Path:
    path = Path(target).resolve()
    for original in PROTECTED_PATHS:
        if path == original.resolve() or (path.exists() and original.exists() and path.samefile(original)):
            raise ValueError(f"受保护的数据文件 {original.name}，请使用独立的工作副本")
        if any(path == Path(str(original.resolve()) + suffix) for suffix in ("-wal", "-shm", "-journal")):
            raise ValueError(f"不能覆盖 SQLite 辅助文件 {path}")
    if existing and not path.is_file():
        raise FileNotFoundError(f"请先复制离线工作库到 {path}")
    return path
