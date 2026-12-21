"""Win11 零后台常驻定时巡检管理（原生任务计划程序：默认周一至周五 22:30 交易所份额公布后运行，错过关机则下次开机自动补跑）."""

from __future__ import annotations

import base64
import json
import os
import logging
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from src.config import ROOT_DIR

logger = logging.getLogger(__name__)

# 新的任务计划程序名称（免管理员权限，零常驻后台）
TASK_NAME = "GJDJK_DailyCheck"
# 历史遗留开机启动注册表键（切换至晚间定时任务时自动清理，避免白天重复无效运行）
REG_RUN_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
LEGACY_REG_NAME = "GJDJK_NationalTeamMonitor"

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$", re.ASCII)


def normalize_schedule_time(raw: str | None, default: str = "22:30") -> str:
    s = (raw or "").strip()
    if _TIME_RE.match(s):
        return s
    return default


def _get_pythonw_path() -> Path:
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    return pyw if pyw.exists() else exe


def _get_launch_exec_and_args() -> tuple[str, str]:
    """区分便携版 EXE 与源码运行环境，返回任务计划程序的 (Execute, Argument)."""
    if getattr(sys, "frozen", False):
        return str(Path(sys.executable).resolve()), "--scheduled-check"
    pyw = _get_pythonw_path()
    entry = ROOT_DIR / "app.py"
    return str(pyw), f'"{entry}" --scheduled-check'


def get_startup_command() -> str:
    exe, arg = _get_launch_exec_and_args()
    return f'"{exe}" {arg}'


def _run_ps(script: str, timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
    creationflags = 0x08000000 if sys.platform == "win32" else 0
    ps = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    # Windows PowerShell 的原生命令行二次解析会丢掉带空格脚本路径的内层引号。
    text = "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n" + script
    encoded = base64.b64encode(text.encode("utf-16le")).decode("ascii")
    return subprocess.run(
        [str(ps), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=creationflags,
    )


def _remove_legacy_registry_run() -> None:
    if sys.platform != "win32":
        return
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_PATH, 0, winreg.KEY_SET_VALUE) as key:
            try:
                winreg.DeleteValue(key, LEGACY_REG_NAME)
            except FileNotFoundError:
                pass
    except Exception:
        pass


def _norm_path(raw: Any) -> str:
    s = str(raw or "").strip().strip('"')
    if not s:
        return ""
    try:
        return os.path.normcase(str(Path(s).resolve()))
    except OSError:
        return os.path.normcase(os.path.normpath(s))


def _task_matches_current_install(
    act_exec: Any,
    act_args: Any,
    act_workdir: Any,
) -> tuple[bool, str]:
    """核对已注册计划任务的程序、参数与工作目录是否指向当前运行目录，防止便携版换目录升级后仍跑旧版。"""
    exp_exec, exp_args = _get_launch_exec_and_args()
    exp_wd = _norm_path(ROOT_DIR)
    reg_wd_raw = str(act_workdir or "").strip().strip('"')
    reg_wd = _norm_path(reg_wd_raw)
    reg_exec = _norm_path(act_exec)
    if reg_exec != _norm_path(exp_exec):
        return False, reg_wd_raw
    if reg_wd and reg_wd != exp_wd:
        return False, reg_wd_raw
    if not reg_wd:
        return False, ""
    if str(act_args or "").strip().casefold() != exp_args.strip().casefold():
        return False, reg_wd_raw
    return True, reg_wd_raw


def get_autostart_info() -> dict[str, Any]:
    """查询 Win11 任务计划程序定时巡检状态."""
    if sys.platform != "win32":
        return {
            "enabled": False, "schedule_time": "22:30", "mode": "none", "next_run": None,
            "task_name": TASK_NAME, "matches_current_dir": True, "registered_workdir": "",
        }

    ps = f"""
$ErrorActionPreference = 'Stop'
$t = $null
try {{
  $t = Get-ScheduledTask -TaskPath '\\' -TaskName '{TASK_NAME}' -ErrorAction Stop
}} catch {{
  if ($_.CategoryInfo.Category -ne 'ObjectNotFound' -or
      ($_.FullyQualifiedErrorId -notlike 'CmdletizationQuery_NotFound,*' -and
       $_.FullyQualifiedErrorId -notlike 'CmdletizationQuery_NotFound_TaskName,*')) {{
    throw
  }}
}}
if ($null -eq $t) {{
  @{{ enabled = $false; mode = 'none' }} | ConvertTo-Json -Compress
}} else {{
  $info = Get-ScheduledTaskInfo -TaskPath '\\' -TaskName '{TASK_NAME}' -ErrorAction SilentlyContinue
  $trigTime = ''
  if ($t.Triggers -and $t.Triggers.Count -gt 0 -and $t.Triggers[0].StartBoundary) {{
    try {{
      $dt = [DateTime]::Parse($t.Triggers[0].StartBoundary)
      $trigTime = $dt.ToString('HH:mm')
    }} catch {{}}
  }}
  $nextRun = $null
  if ($info -and $info.NextRunTime -and $info.NextRunTime.Year -gt 2000) {{
    $nextRun = $info.NextRunTime.ToString('yyyy-MM-dd HH:mm')
  }}
  $actExec = ''
  $actArgs = ''
  $actWd = ''
  if ($t.Actions -and $t.Actions.Count -gt 0) {{
    $actExec = [string]$t.Actions[0].Execute
    $actArgs = [string]$t.Actions[0].Arguments
    $actWd = [string]$t.Actions[0].WorkingDirectory
  }}
  @{{
    enabled = ($t.State -ne 'Disabled')
    mode = 'task_scheduler'
    schedule_time = $trigTime
    start_when_available = [bool]$t.Settings.StartWhenAvailable
    next_run = $nextRun
    state = [string]$t.State
    action_exec = $actExec
    action_args = $actArgs
    action_workdir = $actWd
  }} | ConvertTo-Json -Compress
}}
"""
    try:
        res = _run_ps(ps, timeout=10.0)
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout.strip().splitlines()[-1])
            if not isinstance(data, dict) or type(data.get("enabled")) is not bool:
                raise ValueError("无效的任务计划状态")
            mode = data.get("mode", "none")
            matches_dir = True
            reg_wd = ""
            if mode == "task_scheduler" and any(k in data for k in ("action_exec", "action_args", "action_workdir")):
                matches_dir, reg_wd = _task_matches_current_install(
                    data.get("action_exec"),
                    data.get("action_args"),
                    data.get("action_workdir"),
                )
            return {
                "enabled": data["enabled"],
                "schedule_time": normalize_schedule_time(data.get("schedule_time"), "22:30"),
                "mode": mode,
                "start_when_available": bool(data.get("start_when_available", True)),
                "next_run": data.get("next_run"),
                "task_name": TASK_NAME,
                "matches_current_dir": matches_dir,
                "registered_workdir": reg_wd,
            }
        logger.warning("Query scheduled task exited with status %s", res.returncode)
    except Exception as e:
        logger.warning("Query scheduled task failed: %s", type(e).__name__)
    return {
        "enabled": False, "schedule_time": "22:30", "mode": "unavailable",
        "next_run": None, "task_name": TASK_NAME, "matches_current_dir": True,
        "registered_workdir": "", "error": "未能读取 Windows 任务计划，请稍后重试",
    }


def is_autostart_enabled() -> bool:
    return bool(get_autostart_info().get("enabled"))


def set_autostart(enabled: bool, schedule_time: str = "22:30") -> tuple[bool, str]:
    """
    启用/禁用 Win11 原生每日盘后定时巡检任务（默认 22:30，开启 StartWhenAvailable 错过自动补跑），
    并自动清理旧版开机启动注册表项，确保零后台常驻且只在出结论后运行。
    """
    if sys.platform != "win32":
        return False, "当前非 Windows 系统"

    clean_time = normalize_schedule_time(schedule_time, "")
    if enabled and not clean_time:
        return False, "巡检时间格式错误，示例 22:30"
    if not enabled:
        ps_del = f"""
$ErrorActionPreference = 'Stop'
$t = $null
try {{
  $t = Get-ScheduledTask -TaskPath '\\' -TaskName '{TASK_NAME}' -ErrorAction Stop
}} catch {{
  if ($_.CategoryInfo.Category -ne 'ObjectNotFound' -or
      ($_.FullyQualifiedErrorId -notlike 'CmdletizationQuery_NotFound,*' -and
       $_.FullyQualifiedErrorId -notlike 'CmdletizationQuery_NotFound_TaskName,*')) {{
    throw
  }}
}}
if ($null -ne $t) {{
  $t | Unregister-ScheduledTask -Confirm:$false -ErrorAction Stop
}}
Write-Output 'OK'
"""
        try:
            res = _run_ps(ps_del)
            if res.returncode == 0 and res.stdout.strip() == "OK":
                _remove_legacy_registry_run()
                return True, "已关闭每日自动定时巡检"
            return False, (res.stderr or res.stdout or "关闭计划任务失败").strip()
        except Exception as e:
            logger.warning("Disable scheduled task failed: %s", type(e).__name__)
            return False, "关闭巡检任务失败，请检查任务计划程序是否可用"

    exec_path, arg_str = _get_launch_exec_and_args()
    exec_ps = exec_path.replace("'", "''")
    arg_ps = arg_str.replace("'", "''")
    workdir = str(ROOT_DIR).replace("'", "''")
    ps_reg = f"""
$ErrorActionPreference = 'Stop'
$act = New-ScheduledTaskAction -Execute '{exec_ps}' -Argument '{arg_ps}' -WorkingDirectory '{workdir}'
$trg = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At '{clean_time}'
$set = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskPath '\\' -TaskName '{TASK_NAME}' -Action $act -Trigger $trg -Settings $set -Description 'A股国家队动向监控(GJDJK)：周一至周五盘后官方份额公布后自动静默巡检，有买入/卖出确认才弹窗，错过关机下次开机自动补跑，零后台常驻' -Force | Out-Null
Write-Output 'OK'
"""
    try:
        res = _run_ps(ps_reg)
        if res.returncode == 0 and res.stdout.strip() == "OK":
            _remove_legacy_registry_run()
            return True, f"已设置周一至周五 {clean_time} 自动盘后巡检（有确认买卖才弹窗，无则静默退出；错过关机时下次开机自动补跑）"
        err = (res.stderr or res.stdout or "注册计划任务失败").strip()
        logger.warning("Register scheduled task failed: %s", err)
        return False, err
    except Exception as e:
        logger.warning("Register scheduled task exception: %s", type(e).__name__)
        return False, "注册巡检任务失败，请检查任务计划程序是否可用"
