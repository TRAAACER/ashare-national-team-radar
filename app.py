"""
国家队动向监控 (GJDJK) Win11 零后台常驻主入口。

三种极简生命周期（彻底告别托盘常驻与内存占用）：
  1. pythonw.exe app.py                     # 双击快捷方式打开独立浅色桌面窗，点右上角 × 优雅落盘并彻底关闭全部进程！
  2. pythonw.exe app.py --scheduled-check   # 每晚 22:30 官方份额公布后自动巡检（错过关机则下次开机补跑）→ 仅在有核实结论异动或数据源异常时弹大卡片，无事直接退出(0 MB)！
  3. python app.py --sync-only              # 命令行立即执行一次同步检查并退出
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import threading
import time
import traceback
from pathlib import Path


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="A股国家队动向监控 Win11 零后台桌面版")
    parser.add_argument(
        "--scheduled-check",
        action="store_true",
        help="每日盘后定时巡检（默认每晚22:30，错过关机则下次开机补跑）：自动联网探活→核实份额与底牌→仅在核实异动或接口异常时弹窗→立刻退出",
    )
    parser.add_argument("--boot-check", action="store_true", help="兼容旧参数，同 --scheduled-check")
    parser.add_argument("--delay", type=int, default=0, help="启动前额外等待秒数（默认 0，改用智能联网探活）")
    parser.add_argument("--sync-only", action="store_true", help="命令行执行一次智能同步并退出")
    parser.add_argument("--force", action="store_true", help="配合 --sync-only 强制全量重刷")
    parser.add_argument("--server-only", action="store_true", help="仅启动本地 Web 服务（调试用）")
    parser.add_argument("--alert-payload", type=str, default="", help="内部参数：以独立进程展示大号置顶提醒卡片")
    parser.add_argument("--enable-schedule", action="store_true", help="注册每晚 22:30 自动定时巡检任务并退出")
    parser.add_argument("--disable-schedule", action="store_true", help="取消每日自动定时巡检任务并退出")
    parser.add_argument("--schedule-time", type=str, default="22:30", help="配合 --enable-schedule 指定巡检时间（默认 22:30）")
    parser.add_argument("--self-test", action="store_true", help="快速自检打包资源、配置与核心模块并退出")
    parser.add_argument("--self-test-out", type=str, default="", help="可选：将自检结果写入指定文件（供无控制台 EXE 验证）")
    return parser


def _run_self_test_cli(self_test_out: str = "") -> None:
    """打包资源与模块自检（不污染正式库；异常含顶层导入错误写入输出文件与 stderr 后返回码 1，避免 windowed EXE 弹阻塞框）。"""
    try:
        import requests  # noqa: F401
        import uvicorn  # noqa: F401
        from src.config import DATA_DIR  # noqa: F401
        from src.db import Database  # noqa: F401
        from src.icon_gen import ensure_ico_file  # noqa: F401
        from src.release_check import run_self_test
        from src.server import create_app  # noqa: F401
        from src.sync_service import SyncService  # noqa: F401
        from src.window import launch_desktop_window  # noqa: F401

        result = run_self_test()
        if self_test_out:
            out_path = Path(self_test_out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(result + "\n", encoding="utf-8")
        if sys.stdout is not None:
            print(result)
    except Exception as exc:
        err_text = f"SELF_TEST_FAILED: {type(exc).__name__}: {exc}\n{traceback.format_exc()}"
        if self_test_out:
            try:
                out_path = Path(self_test_out)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(err_text, encoding="utf-8")
            except Exception:
                pass
        if sys.stderr is not None:
            print(err_text, file=sys.stderr)
        raise SystemExit(1) from None


# 必须在导入第三方/业务模块前拦截 --self-test，防止冻结 --windowed (runw.exe) 因顶层缺依赖弹阻塞式错误框。
if __name__ == "__main__" and "--self-test" in sys.argv[1:] and not ({"-h", "--help"} & set(sys.argv[1:])):
    _early_args = _build_parser().parse_args()
    if _early_args.self_test and not _early_args.alert_payload:
        _run_self_test_cli(_early_args.self_test_out)
        raise SystemExit(0)

import requests
import uvicorn

from src.config import DATA_DIR
from src.db import Database
from src.icon_gen import ensure_ico_file
from src.server import create_app
from src.sync_service import SyncService
from src.window import launch_desktop_window, focus_desktop
from src.desktop_runtime import LOOPBACK, Instance, bind_listener, desktop_instance, drain_service

SHUTDOWN_DRAIN_TIMEOUT_SEC = 18.0
_SHUTDOWN_TIMED_OUT = False


def setup_logging() -> None:
    log_dir = DATA_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    if sys.stdout is None or sys.stderr is None:
        stdio_fp = open(log_dir / "stdio.log", "a", encoding="utf-8")
        if sys.stdout is None:
            sys.stdout = stdio_fp
        if sys.stderr is None:
            sys.stderr = stdio_fp
    log_file = log_dir / "app.log"
    handlers: list[logging.Handler] = [logging.FileHandler(log_file, encoding="utf-8")]
    if sys.stdout is not None and hasattr(sys.stdout, "isatty") and sys.stdout.isatty():
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
    )


def _is_already_running(port: int, *, expected_pid: int | None = None) -> bool:
    try:
        with requests.Session() as s:
            s.trust_env = False
            r = s.get(f"http://{LOOPBACK}:{port}/api/status?brief=true", timeout=1.0, allow_redirects=False)
        if r.status_code != 200:
            return False
        data = r.json()
        return (isinstance(data, dict) and data.get("app_id") == "GJDJK"
                and (expected_pid is None or data.get("server_pid") == expected_pid))
    except Exception:
        return False


def _wait_for_server(port: int, timeout_sec: float = 10.0, *, worker: threading.Thread | None = None) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if worker is not None and not worker.is_alive():
            return False
        if _is_already_running(port, expected_pid=os.getpid()):
            return True
        time.sleep(0.1)
    return False


def _wait_for_network(max_wait_sec: float = 25.0) -> bool:
    """联网快速探活：晚上在线时 0.1 秒立即返回；错过任务刚开机补跑时最多平滑等待 25 秒待网卡就绪."""
    import socket

    deadline = time.monotonic() + max(0.0, max_wait_sec)
    hosts = [("223.5.5.5", 53), ("114.114.114.114", 53), ("hq.sinajs.cn", 80)]
    ready = threading.Event()

    def probe() -> None:
        # socket timeout 不能约束系统 DNS 解析。只在后台执行探测，且每次重试共享截止时间。
        while True:
            for addr in hosts:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                try:
                    with socket.create_connection(addr, timeout=min(1.5, remaining)):
                        ready.set()
                        return
                except OSError:
                    continue
            time.sleep(min(1.5, max(0.0, deadline - time.monotonic())))

    if max_wait_sec <= 0:
        return False
    threading.Thread(target=probe, name="gjdjk-network-probe", daemon=True).start()
    return ready.wait(max(0.0, deadline - time.monotonic()))


def _activate_existing(instance: Instance) -> None:
    """先验证锁中登记的 PID。首窗尚在初始化时等待其就绪，不创建第二个服务。"""
    deadline = time.monotonic() + 12.0
    while time.monotonic() < deadline:
        owner = instance.read_owner()
        if owner is not None and _is_already_running(owner.port, expected_pid=owner.pid):
            if owner.server_only:
                launch_desktop_window(f"http://{LOOPBACK}:{owner.port}")
                return
            if sys.platform != "win32" or focus_desktop(owner.pid):
                return
        time.sleep(0.25)
    logging.getLogger("gjdjk.app").warning("已有实例未就绪或无法唤回，请检查已打开的窗口")
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, "正在运行中，请切换到已打开的看板。", "国家队动向监控", 0x40)


def _run_desktop(instance: Instance, db: Database, service: SyncService, *, server_only: bool) -> None:
    global _SHUTDOWN_TIMED_OUT
    logger = logging.getLogger("gjdjk.app")
    preferred = int(db.get_settings().get("server_port", 18688))
    with bind_listener(preferred, allow_fallback=not server_only) as listener:
        port = listener.getsockname()[1]
        url = f"http://{LOOPBACK}:{port}"
        logger.info("监听本机地址 %s", url)
        config = uvicorn.Config(
            create_app(db, service), host=LOOPBACK, port=port,
            log_level="warning", log_config=None, access_log=False,
            proxy_headers=False, timeout_keep_alive=3, timeout_graceful_shutdown=4,
        )
        server = uvicorn.Server(config)
        worker = threading.Thread(
            target=server.run, kwargs={"sockets": [listener]}, daemon=True, name="gjdjk-http",
        )
        worker.start()
        try:
            if not _wait_for_server(port, timeout_sec=12.0, worker=worker) or not server.started:
                logger.error("本机服务未能就绪，端口 %d", port)
                raise SystemExit(1)
            instance.publish(port, server_only)
            service.run_in_background(trigger="open")
            if server_only:
                while worker.is_alive():
                    worker.join(timeout=1.0)
            else:
                launch_desktop_window(url, owns_server=True)
        except KeyboardInterrupt:
            pass
        finally:
            _SHUTDOWN_TIMED_OUT = drain_service(service, server, worker, SHUTDOWN_DRAIN_TIMEOUT_SEC)


def main() -> None:
    global _SHUTDOWN_TIMED_OUT
    _SHUTDOWN_TIMED_OUT = False
    args = _build_parser().parse_args()

    # 独立提醒弹窗子进程模式（便携版 EXE 与源码版通用）
    if args.alert_payload:
        from src.alert_dialog import _run_alert_main

        _run_alert_main(args.alert_payload)
        return

    # 打包资源与模块自检模式（供测试或直接调用 main() 时复用同一自检逻辑）
    if args.self_test:
        _run_self_test_cli(args.self_test_out)
        return

    # 快捷开关 Win11 每日定时巡检任务（供便携版 .bat 双击调用）
    if args.enable_schedule or args.disable_schedule:
        from src.autostart import normalize_schedule_time, set_autostart

        enable_flag = bool(args.enable_schedule)
        t_str = normalize_schedule_time(args.schedule_time, "")
        ok, msg = set_autostart(enable_flag, schedule_time=t_str)
        if ok:
            try:
                patch = {"auto_start_enabled": enable_flag}
                if enable_flag:
                    patch["auto_schedule_time"] = t_str
                Database().update_settings(patch)
            except Exception as exc:
                ok = False
                msg = f"计划任务已变更，但数据库配置保存失败，需人工核对：{exc}"
        if sys.stdout is not None:
            print(msg)
        if getattr(sys, "frozen", False) and sys.platform == "win32":
            import ctypes

            ctypes.windll.user32.MessageBoxW(0, msg, "国家队动向监控 · 定时巡检设置", 0x00000040 if ok else 0x00000030)
        if not ok:
            raise SystemExit(1)
        return

    setup_logging()
    logger = logging.getLogger("gjdjk.app")
    ensure_ico_file()

    # 只串行化桌面与本地 HTTP 服务。计划任务和 CLI 继续走数据库同步租约。
    if not (args.sync_only or args.scheduled_check or args.boot_check):
        with desktop_instance(DATA_DIR) as instance:
            if not instance.owned:
                if not args.server_only:
                    _activate_existing(instance)
                return
            db = Database()
            db.mark_stale_sync_runs_interrupted()
            _run_desktop(instance, db, SyncService(db), server_only=args.server_only)
        return

    db = Database()
    recovered = db.mark_stale_sync_runs_interrupted()
    if recovered:
        logger.info("Recovered %d interrupted sync_runs record(s) from previous exit.", recovered)

    sync_service = SyncService(db)

    # 模式 A：命令行手动同步
    if args.sync_only:
        res = sync_service.run_smart_sync(trigger="manual", force=args.force)
        logger.info("Sync-only result: %s", res)
        print(res)
        if res["status"] not in ("ok", "skipped"):
            raise SystemExit(1)
        return

    # 模式 B：每日晚间定时巡检 / 错过开机补跑（零常驻！）
    if args.scheduled_check or args.boot_check:
        if args.delay > 0:
            logger.info("Scheduled check waiting %ds...", args.delay)
            time.sleep(args.delay)
        if not _wait_for_network(max_wait_sec=25.0):
            logger.warning("Network not reachable after 25s; attempting sync anyway so health monitor can track.")
        trig = "scheduled" if args.scheduled_check else "boot"
        res = sync_service.run_smart_sync(trigger=trig, force=False)
        logger.info("Scheduled check result: %s", res)
        if res["status"] not in ("ok", "skipped", "busy"):
            raise SystemExit(1)
        return


def _run_entrypoint() -> None:
    try:
        main()
    except SystemExit as exc:
        if _SHUTDOWN_TIMED_OUT:
            logging.shutdown()
            code = exc.code if isinstance(exc.code, int) else (1 if exc.code else 0)
            os._exit(code)
        raise
    except Exception:
        log_dir = DATA_DIR / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "crash.log").write_text(traceback.format_exc(), encoding="utf-8")
        if _SHUTDOWN_TIMED_OUT:
            if sys.stderr is not None:
                traceback.print_exc(file=sys.stderr)
            logging.shutdown()
            os._exit(1)
        raise
    if _SHUTDOWN_TIMED_OUT:
        logging.shutdown()
        os._exit(0)


if __name__ == "__main__":
    _run_entrypoint()
