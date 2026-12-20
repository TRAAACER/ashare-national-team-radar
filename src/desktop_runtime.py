"""单实例登记与回环监听。锁由操作系统随句柄释放，不依赖 PID 文件是否残留。"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import errno
import json
import logging
import os
from pathlib import Path
import socket
import stat
import time
from typing import BinaryIO, Iterator

LOOPBACK = "127.0.0.1"
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Owner:
    pid: int
    port: int
    server_only: bool


class Instance:
    def __init__(self, handle: BinaryIO, owned: bool):
        self._handle = handle
        self.owned = owned

    def publish(self, port: int, server_only: bool) -> None:
        if not self.owned:
            raise RuntimeError("只有持锁进程可以登记服务")
        # 字节零在 Windows 上独占。其余字节只有服务就绪后才写入。
        msg = json.dumps(vars(Owner(os.getpid(), port, server_only))).encode("ascii")
        self._handle.seek(1)
        self._handle.write(msg)
        self._handle.truncate()

    def read_owner(self) -> Owner | None:
        self._handle.seek(1)
        try:
            owner = Owner(**json.loads(self._handle.read(512)))
            if (type(owner.pid) is int and 0 < owner.pid < 2**32
                    and type(owner.port) is int and 1024 <= owner.port <= 65535
                    and type(owner.server_only) is bool):
                return owner
        except (ValueError, TypeError, UnicodeError):
            # 正在启动、发布或关闭的实例可能还没有完整登记。
            pass
        return None


def _try_lock(handle: BinaryIO) -> bool:
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise
    return True


@contextmanager
def desktop_instance(data_dir: Path) -> Iterator[Instance]:
    """同一便携目录仅运行一个服务。无论正常退出或崩溃均由内核回收锁。"""
    data_dir.mkdir(exist_ok=True, parents=True)
    path = data_dir / "desktop.lock"
    if path.is_symlink():
        raise ValueError("单实例锁不允许符号链接")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "r+b", buffering=0) as handle:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("单实例锁文件异常")
        owned = _try_lock(handle)
        if owned:
            handle.seek(0)
            handle.write(b" ")
            handle.truncate()
        try:
            yield Instance(handle, owned)
        finally:
            if owned:
                # 不删除锁文件，防止等待者持有旧 inode 造成双主。
                handle.truncate(1)


def bind_listener(preferred: int, *, allow_fallback: bool) -> socket.socket:
    """在启动服务前取得并保留监听权。冲突时永不访问占用方的页面。"""
    if not 1024 <= preferred <= 65535:
        raise ValueError("本地服务端口应在 1024–65535 之间")
    for port in ([preferred, 0] if allow_fallback else [preferred]):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind((LOOPBACK, port))
            sock.listen(128)
            sock.setblocking(False)
            return sock
        except OSError as exc:
            sock.close()
            busy = (exc.errno in (errno.EADDRINUSE, errno.EACCES)
                    or getattr(exc, "winerror", None) in (10013, 10048))
            if not port or not allow_fallback or not busy:
                raise
            logger.warning("本机端口 %d 被占用或被保留，本次窗口改用系统分配的端口", preferred)
    raise RuntimeError("未能创建本地监听器")


def drain_service(service, server, worker, timeout: float) -> bool:
    """先阻止新请求及同步，再限时排空工作线程。返回是否需要最终进程退出兜底。"""
    server.should_exit = True
    service.request_stop()
    deadline = time.monotonic() + max(0.0, timeout)
    drained = service.wait_idle(timeout=min(3.0, max(0.0, timeout)))
    while not drained:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.warning("同步排空超时（%.1f 秒），释放残余租约", timeout)
            service.release_lease_on_shutdown_timeout()
            break
        drained = service.wait_idle(timeout=min(1.0, remaining))
    worker.join(timeout=5.0)
    if worker.is_alive():
        logger.warning("本地服务退出超时，请求中断遗留连接")
        server.force_exit = True
        worker.join(timeout=1.0)
    return not drained or worker.is_alive()
