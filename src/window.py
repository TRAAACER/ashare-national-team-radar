"""独立 Win11 桌面应用窗口启动器（优先 pywebview WebView2，无缝降级 Edge --app）."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import webbrowser
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from src.config import DATA_DIR, ROOT_DIR


def _find_edge_exe() -> str | None:
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe"),
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    return None


def launch_edge_fallback(url: str) -> subprocess.Popen | None:
    edge = _find_edge_exe()
    if edge:
        profile_dir = DATA_DIR / "edge_app_profile"
        profile_dir.mkdir(parents=True, exist_ok=True)
        return subprocess.Popen(
            [
                edge,
                f"--app={url}",
                f"--user-data-dir={profile_dir}",
                "--window-size=1360,860",
                "--disable-background-mode",
                "--no-first-run",
            ]
        )
    webbrowser.open(url)
    return None


def launch_desktop_window(url: str, *, owns_server: bool = False) -> None:
    """在当前进程主线程运行窗口。复用已有服务时也无须让冻结版 EXE 执行 -m。"""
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
            title="国家队动向监控 · GJDJK",
            url=url,
            width=1360,
            height=860,
            min_size=(980, 660),
            background_color="#F4F6FA",
            text_select=True,
        )
        webview.start(gui="edgechromium", debug=False)
    except Exception as e:
        logging.basicConfig(filename=str(log_dir / "window.log"), level=logging.INFO)
        logging.exception("pywebview failed, falling back to Edge --app: %s", e)
        proc = launch_edge_fallback(url)
        if proc is not None:
            proc.wait()
        elif owns_server and sys.platform == "win32":
            # 默认浏览器没有可等待的进程句柄，明确保留一个可关闭的服务窗口。
            import ctypes

            ctypes.windll.user32.MessageBoxW(
                0, f"请在浏览器查看 {url}，点击确定关闭本地服务。", "国家队动向监控", 0x40,
            )


if __name__ == "__main__":
    target_url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:18688"
    launch_desktop_window(target_url)
