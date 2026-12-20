"""仅打开本机会话。主线程驱动 WebView2，缺少运行时时降级为独立 Edge 窗口。"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import tempfile
import webbrowser
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from src.config import DATA_DIR

TITLE = "国家队动向监控 · GJDJK"


def focus_desktop(pid: int) -> bool:
    """按进程和标题定位已有窗口。64 位 HWND 不经过 ctypes 默认的 32 位参数。"""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes as wt

    api = ctypes.WinDLL("user32", use_last_error=True)
    callback = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    api.EnumWindows.argtypes = [callback, wt.LPARAM]
    api.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    api.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    api.IsWindowVisible.argtypes = [wt.HWND]
    api.IsIconic.argtypes = [wt.HWND]
    api.ShowWindowAsync.argtypes = [wt.HWND, ctypes.c_int]
    api.SetForegroundWindow.argtypes = [wt.HWND]
    api.FlashWindow.argtypes = [wt.HWND, wt.BOOL]
    found = False

    @callback
    def visit(hwnd, _):
        nonlocal found
        process = wt.DWORD()
        api.GetWindowThreadProcessId(hwnd, ctypes.byref(process))
        if process.value != pid or not api.IsWindowVisible(hwnd):
            return True
        title = ctypes.create_unicode_buffer(256)
        api.GetWindowTextW(hwnd, title, len(title))
        if title.value != TITLE:
            return True
        if api.IsIconic(hwnd):
            api.ShowWindowAsync(hwnd, 9)  # SW_RESTORE
        if not api.SetForegroundWindow(hwnd):
            api.FlashWindow(hwnd, True)
        found = True
        return False

    api.EnumWindows(visit, 0)
    return found


def _find_edge_exe() -> str | None:
    for var in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        root = os.environ.get(var)
        if root:
            exe = Path(root) / "Microsoft/Edge/Application/msedge.exe"
            if exe.is_absolute() and exe.is_file():
                return str(exe)
    return None


def _browser_fallback(url: str, *, owns_server: bool) -> None:
    edge = _find_edge_exe()
    if edge:
        # 复用浏览器现有 profile 时 Popen 可能立即返回，导致刚打开页面本机服务就退出。
        try:
            with tempfile.TemporaryDirectory(
                dir=DATA_DIR, prefix="edge_session_", ignore_cleanup_errors=True,
            ) as profile:
                subprocess.run(
                    [edge, f"--app={url}", f"--user-data-dir={profile}", "--window-size=1360,860",
                     "--disable-background-mode", "--no-first-run", "--no-default-browser-check"],
                    check=True,
                )
            return
        except (OSError, subprocess.CalledProcessError):
            logging.exception("独立 Edge 窗口不可用，尝试默认浏览器")
    if not webbrowser.open(url):
        raise RuntimeError(f"无法启动本地看板浏览器，地址为 {url}")
    if owns_server:
        if sys.platform == "win32":
            import ctypes
            ctypes.windll.user32.MessageBoxW(
                0, f"请在浏览器查看 {url}，点击确定关闭本地服务。", "国家队动向监控", 0x40,
            )
        elif sys.stdin is not None and sys.stdin.isatty():
            input(f"请在浏览器查看 {url}，按回车关闭本地服务。")


def launch_desktop_window(url: str, *, owns_server: bool = False) -> None:
    """桌面窗口只接受本机服务的根地址，拒绝命令行传入的任意外部页面。"""
    target = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{3,4})/?", url)
    if not target or not 1024 <= int(target.group(1)) <= 65535:
        raise ValueError("无效的本地看板地址")
    log_dir = DATA_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    if sys.stdout is None or sys.stderr is None:
        log_fp = open(log_dir / "window.log", "a", encoding="utf-8")
        if sys.stdout is None:
            sys.stdout = log_fp
        if sys.stderr is None:
            sys.stderr = log_fp
    try:
        import webview
        webview.create_window(
            title=TITLE, url=url, width=1360, height=860, min_size=(980, 660),
            background_color="#F4F6FA", text_select=True,
        )
        webview.start(gui="edgechromium", debug=False)
    except Exception:
        logging.exception("WebView2 启动失败，尝试 Edge")
        _browser_fallback(url, owns_server=owns_server)


if __name__ == "__main__":
    launch_desktop_window(sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:18688")
