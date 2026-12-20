"""大号、置顶、需手动确认关闭的 Win11 桌面异动提醒卡片."""

from __future__ import annotations

import ctypes
import html
import json
import logging
import os
import stat
import threading
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from src.config import DATA_DIR, ROOT_DIR


_MAX_PAYLOAD = 512 * 1024


def show_large_alert_dialog(
    title: str,
    body: str,
    *,
    verdict_code: str = "STRONG_BUY",
    verdict_label: str = "",
    trade_date: str = "",
    total_net_flow_yi: float | None = None,
    nt_est_low_yi: float | None = None,
    nt_est_mid_yi: float | None = None,
    nt_est_high_yi: float | None = None,
    confidence: float | None = None,
    group_blocks: list[dict[str, Any]] | None = None,
) -> tuple[bool, str]:
    """
    以独立无黑框进程弹出大号置顶提醒卡片，调用方无需阻塞。
    卡片没有自动消失计时器，必须用户手动点“我知道了”或“打开完整看板”或右上角 × 才会关闭。
    """
    payload = {
        "title": title,
        "body": body,
        "verdict_code": verdict_code,
        "verdict_label": verdict_label,
        "trade_date": trade_date,
        "total_net_flow_yi": total_net_flow_yi,
        "nt_est_low_yi": nt_est_low_yi,
        "nt_est_mid_yi": nt_est_mid_yi,
        "nt_est_high_yi": nt_est_high_yi,
        "confidence": confidence,
        "group_blocks": group_blocks or [],
    }
    tmp_path = None
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(raw) > _MAX_PAYLOAD:
            raise ValueError("提醒过长，未启动弹窗")
        fd, tmp_path = tempfile.mkstemp(prefix="alert_", suffix=".json", dir=str(DATA_DIR))
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        creationflags = 0x08000000 if sys.platform == "win32" else 0
        env = os.environ.copy()
        if getattr(sys, "frozen", False):
            env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
            cmd = [sys.executable, "--alert-payload", tmp_path]
        else:
            exe = Path(sys.executable)
            pyw = exe.with_name("pythonw.exe")
            runner = str(pyw if pyw.exists() else exe)
            env["PYTHONPATH"] = str(ROOT_DIR)
            cmd = [runner, "-m", "src.alert_dialog", tmp_path]
        subprocess.Popen(
            cmd,
            cwd=str(ROOT_DIR),
            env=env,
            creationflags=creationflags,
        )
        return True, "ok"
    except Exception as e:
        if tmp_path is not None:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except OSError:
                logging.exception("无法清理未送达的临时通知")
        return False, str(e)


def _consume_payload(payload_path: str) -> dict[str, Any]:
    """仅消费本程序生成的临时卡片。拒绝外部路径、链接和非通知文件。"""
    path = Path(payload_path)
    if (
        not re.fullmatch(r"alert_[a-z0-9_]{8}\.json", path.name)
        or path.parent.resolve() != DATA_DIR.resolve()
        or path.is_symlink()
        or not path.is_file()
    ):
        raise ValueError("无效的临时通知路径")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_PAYLOAD:
            raise ValueError("无效的临时通知文件")
        payload = json.loads(f.read(_MAX_PAYLOAD + 1))
    if not isinstance(payload, dict) or any(
        not isinstance(payload.get(k), str) for k in ("title", "body", "verdict_code")
    ):
        raise ValueError("无效的通知内容")
    if not os.path.samestat(info, path.lstat()):
        raise ValueError("临时通知文件已更换")
    # 两个进程若同时读取，仅删除成功的一方可以展示。
    path.unlink()
    return payload


def _theme_for_verdict(code: str) -> tuple[str, str, str]:
    if code == "HEALTH_ALERT":
        return "#EA580C", "#FFF7ED", "#FDBA74"
    if code == "MAINTENANCE_REMINDER":
        return "#4F46E5", "#EEF2FF", "#C7D2FE"
    if code in ("STRONG_BUY", "MODERATE_BUY", "PRELIM_RESCUE"):
        return "#DC2626", "#FEF2F2", "#FECACA"
    if code in ("STRONG_SELL", "MODERATE_SELL", "PRELIM_SELL"):
        return "#16A34A", "#F0FDF4", "#BBF7D0"
    if code in ("ROTATION", "ANNOUNCEMENT", "PRELIM_WATCH"):
        return "#2563EB", "#EFF6FF", "#BFDBFE"
    if code == "ANOMALY_NEW_CHANNEL":
        return "#7C3AED", "#F5F3FF", "#DDD6FE"
    if code in ("CONFLICT", "UNCERTAIN", "SHARES_PARTIAL"):
        return "#D97706", "#FFFBEB", "#FDE68A"
    if code == "WAVE_PULLBACK":
        return "#475569", "#F8FAFC", "#CBD5E1"
    return "#334155", "#F1F5F9", "#CBD5E1"


def _fmt_signed(v: float | None) -> str:
    if v is None:
        return "--"
    return f"{'+' if v > 0 else ''}{v:.1f} 亿"


def _fmt_nt_range(
    low: float | None,
    high: float | None,
    total_net: float | None = None,
    mid: float | None = None,
) -> str:
    if low is None or high is None:
        return "待份额披露"
    if mid is not None:
        if low < -0.05 and high > 0.05:
            return f"分歧 {mid:+.1f}亿（区间 {low:+.1f}~{high:+.1f}）"
        return f"{mid:+.1f}亿（区间 {low:+.1f}~{high:+.1f}）"
    if low < -0.05 and high > 0.05:
        return f"分歧 {low:+.1f} ~ {high:+.1f} 亿"
    if high <= 0.05 and low < -0.05:
        return f"估卖 {abs(min(0.0, high)):.1f} ~ {abs(low):.1f} 亿"
    if low >= -0.05 and high > 0.05:
        return f"估买 {max(0.0, low):.1f} ~ {high:.1f} 亿"
    return "基本未动"


def _nt_direction(low: float | None, high: float | None) -> str:
    if low is None or high is None:
        return "flat"
    if low < -0.05 and high > 0.05:
        return "mixed"
    if low >= -0.05 and high > 0.05:
        return "buy"
    if high <= 0.05 and low < -0.05:
        return "sell"
    return "flat"


def _render_alert_html(p: dict[str, Any]) -> str:
    accent, tint, border = _theme_for_verdict(p.get("verdict_code", ""))
    title = html.escape(p.get("title") or "国家队动向提醒")
    body = html.escape(p.get("body") or "").replace("\n", "<br/>")
    v_label = html.escape(p.get("verdict_label") or "动向提醒")
    t_date = html.escape(p.get("trade_date") or "")
    conf = p.get("confidence")
    conf_html = f'<span class="conf-pill">信号强度 {round(conf)}</span>' if conf is not None else ""

    net_val = p.get("total_net_flow_yi")
    nt_low = p.get("nt_est_low_yi")
    nt_mid = p.get("nt_est_mid_yi")
    nt_high = p.get("nt_est_high_yi")
    nt_str = _fmt_nt_range(nt_low, nt_high, net_val, mid=nt_mid)
    net_str = _fmt_signed(net_val)
    net_color = "#DC2626" if (net_val or 0) > 0.05 else ("#16A34A" if (net_val or 0) < -0.05 else "#0F172A")
    nt_dir = _nt_direction(nt_low, nt_high)
    nt_color = "#DC2626" if nt_dir == "buy" else ("#16A34A" if nt_dir == "sell" else "#475569")

    kpis_html = ""
    if net_val is not None or nt_low is not None:
        kpis_html = f"""
        <div class="kpi-row">
          <div class="kpi">
            <div class="kpi-lbl">宽基全池净申赎</div>
            <div class="kpi-val" style="color:{net_color};">{net_str}</div>
          </div>
          <div class="kpi kpi-hi">
            <div class="kpi-lbl">国家队估算净买卖</div>
            <div class="kpi-val" style="color:{nt_color};">{html.escape(nt_str)}</div>
          </div>
        </div>
        """

    blocks = p.get("group_blocks") or []
    active_blocks = [
        b for b in blocks
        if (b.get("nt_est_mid_yi") is not None and abs(b["nt_est_mid_yi"]) >= 2.0)
        or (b.get("net_flow_yi") is not None and abs(b["net_flow_yi"]) >= 3.0)
    ]
    active_blocks.sort(
        key=lambda x: abs(x["nt_est_mid_yi"]) if x.get("nt_est_mid_yi") is not None else abs(x.get("net_flow_yi") or 0),
        reverse=True,
    )
    blocks_html = ""
    if active_blocks:
        chips = []
        for b in active_blocks[:6]:
            nf = b.get("net_flow_yi")
            b_mid = b.get("nt_est_mid_yi")
            b_dir = _nt_direction(b.get("nt_est_low_yi"), b.get("nt_est_high_yi"))
            c_cls = b_dir if b_dir in ("buy", "sell") else ""
            b_nt = _fmt_nt_range(b.get("nt_est_low_yi"), b.get("nt_est_high_yi"), nf, mid=b_mid)
            chips.append(
                f'<div class="bchip {c_cls}">'
                f'<div class="bchip-name">{html.escape(b.get("group_name", ""))}</div>'
                f'<div class="bchip-val">{html.escape(b_nt)}</div>'
                f'<div class="bchip-sub">全池 {_fmt_signed(nf)}</div>'
                f"</div>"
            )
        blocks_html = f'<div class="blocks-grid">{"".join(chips)}</div>'

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    font-family: "Segoe UI Variable", "Segoe UI", "Microsoft YaHei UI", sans-serif;
    background: #F6F8FB;
    color: #0F172A;
    display: flex;
    flex-direction: column;
    height: 100vh;
    overflow: hidden;
    user-select: text;
  }}
  .top-stripe {{ height: 6px; background: {accent}; flex-shrink: 0; }}
  .wrap {{
    flex: 1;
    min-height: 0;
    overflow-wrap: anywhere;
    padding: 18px 22px 14px;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }}
  .header-row {{
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }}
  .verdict {{
    display: inline-block;
    padding: 4px 12px;
    border-radius: 99px;
    font-size: 13px;
    font-weight: 700;
    background: {tint};
    color: {accent};
    border: 1px solid {border};
  }}
  .conf-pill {{
    padding: 3px 9px;
    border-radius: 99px;
    font-size: 12px;
    font-weight: 600;
    background: #FFFFFF;
    border: 1px solid #E2E8F0;
    color: #475569;
  }}
  .date-txt {{ font-size: 13px; color: #64748B; font-weight: 600; margin-left: auto; }}
  h1 {{ font-size: 18px; font-weight: 800; line-height: 1.35; letter-spacing: -0.01em; }}
  .kpi-row {{ display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }}
  .kpi {{
    background: #FFFFFF;
    border: 1px solid #E5EAF2;
    border-radius: 10px;
    padding: 10px 14px;
  }}
  .kpi-hi {{ background: #F8FAFF; border-color: #DBEAFE; }}
  .kpi-lbl {{ font-size: 12px; color: #64748B; font-weight: 600; }}
  .kpi-val {{ font-size: 20px; font-weight: 800; margin-top: 2px; font-variant-numeric: tabular-nums; }}
  .blocks-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }}
  .bchip {{
    border-radius: 9px;
    padding: 8px 10px;
    border: 1px solid #E2E8F0;
    background: #FFFFFF;
  }}
  .bchip.buy {{ background: #FFF5F5; border-color: #FECACA; }}
  .bchip.sell {{ background: #F0FDF4; border-color: #BBF7D0; }}
  .bchip-name {{ font-size: 12px; font-weight: 700; color: #0F172A; }}
  .bchip-val {{ font-size: 13px; font-weight: 800; margin-top: 2px; }}
  .bchip.buy .bchip-val {{ color: #DC2626; }}
  .bchip.sell .bchip-val {{ color: #16A34A; }}
  .bchip-sub {{ font-size: 11px; color: #64748B; margin-top: 1px; }}
  .summary {{
    background: #FFFFFF;
    border: 1px solid #E5EAF2;
    border-radius: 10px;
    padding: 11px 14px;
    font-size: 13.5px;
    color: #334155;
    line-height: 1.6;
  }}
  .footer {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 12px 22px 16px;
    background: #FFFFFF;
    border-top: 1px solid #E5EAF2;
    flex-shrink: 0;
  }}
  .sticky-hint {{ font-size: 12px; color: #8A94A6; }}
  .btns {{ display: flex; gap: 10px; }}
  button {{
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 8px 16px;
    font-size: 13.5px;
    font-weight: 700;
    cursor: pointer;
    font-family: inherit;
  }}
  button:disabled {{ opacity: 0.65; cursor: wait; }}
  button:focus-visible {{ outline: 2px solid #1D4ED8; outline-offset: 2px; }}
  @media (max-width: 530px) {{
    .footer {{ flex-wrap: wrap; gap: 8px; }}
    .blocks-grid {{ grid-template-columns: repeat(2, 1fr); }}
    .kpi-row {{ grid-template-columns: 1fr; }}
  }}
  .btn-open {{ background: #2563EB; color: #FFFFFF; }}
  .btn-open:hover {{ background: #1D4ED8; }}
  .btn-ok {{ background: #F1F5F9; color: #0F172A; border-color: #CBD5E1; }}
  .btn-ok:hover {{ background: #E2E8F0; }}
</style>
</head>
<body>
  <div class="top-stripe"></div>
  <div class="wrap">
    <div class="header-row">
      <span class="verdict">{v_label}</span>
      {conf_html}
      <span class="date-txt">{t_date}</span>
    </div>
    <h1>{title}</h1>
    {kpis_html}
    {blocks_html}
    <div class="summary">{body}</div>
  </div>
  <div class="footer">
    <span class="sticky-hint">此提醒不会自动关闭，需您手动确认</span>
    <div class="btns">
      <button class="btn-open" disabled data-action="open_dashboard">打开完整看板</button>
      <button class="btn-ok" disabled data-action="dismiss">我知道了</button>
    </div>
  </div>
  <script>
    const buttons = document.querySelectorAll("button[data-action]");
    const setBusy = flag => buttons.forEach(button => {{button.disabled = flag;}});
    window.addEventListener("pywebviewready", () => setBusy(false), {{once: true}});
    if (window.pywebview?.api) setBusy(false);
    buttons.forEach(button => button.addEventListener("click", async () => {{
      setBusy(true);
      try {{
        const ok = await window.pywebview.api[button.dataset.action]();
        if (ok) return;
      }} catch (_) {{}}
      document.querySelector(".sticky-hint").textContent = "操作未完成，请重试或点右上角关闭";
      setBusy(false);
    }}));
  </script>
</body>
</html>"""


def _fallback_win32_box(title: str, body: str) -> None:
    if sys.platform == "win32":
        # MB_OK (0) | MB_ICONINFORMATION (0x40) | MB_TOPMOST (0x40000) | MB_SETFOREGROUND (0x10000)
        ctypes.windll.user32.MessageBoxW(0, body, title, 0x00050040)


def _open_dashboard_process() -> None:
    if getattr(sys, "frozen", False):
        cmd = [sys.executable]
    else:
        pyw = Path(sys.executable).with_name("pythonw.exe")
        cmd = [str(pyw) if pyw.exists() else sys.executable, str(ROOT_DIR / "app.py")]
    subprocess.Popen(
        cmd, cwd=str(ROOT_DIR),
        creationflags=0x08000000 if sys.platform == "win32" else 0,
        env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},
    )


class _AlertActions:
    """PyWebView 可并发调用 JS 桥。一次只允许一个动作，窗口关闭后不再重复启动。"""
    def __init__(self):
        self._gate = threading.Lock()
        self._closed = threading.Event()
        self._opened = False
        self._window = None

    def _bind(self, win) -> None:
        self._window = win
        win.events.closed += self._closed.set

    def _finish(self, open_dashboard: bool) -> bool:
        if not self._gate.acquire(blocking=False):
            return False
        try:
            if self._closed.is_set() or self._window is None:
                return False
            if open_dashboard and not self._opened:
                _open_dashboard_process()
                self._opened = True
            if not self._closed.is_set():
                self._window.destroy()
                self._closed.set()
            return True
        except Exception:
            logging.exception("提醒卡片操作未完成")
            return False
        finally:
            self._gate.release()

    def dismiss(self) -> bool:
        return self._finish(False)

    def open_dashboard(self) -> bool:
        return self._finish(True)


def _run_alert_main(payload_path: str) -> None:
    log_dir = DATA_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    if sys.stdout is None or sys.stderr is None:
        fp = open(log_dir / "alert.log", "a", encoding="utf-8")
        if sys.stdout is None:
            sys.stdout = fp
        if sys.stderr is None:
            sys.stderr = fp

    p = _consume_payload(payload_path)
    try:
        import webview

        actions = _AlertActions()
        is_health = p.get("verdict_code") == "HEALTH_ALERT"
        win_title = "数据源异常预警 · GJDJK" if is_health else "国家队动向异动提醒 · GJDJK"
        maintenance = p.get("verdict_code") == "MAINTENANCE_REMINDER"
        if maintenance:
            win_title = "定期维护提醒 · GJDJK"
        has_blocks = any(
            abs(b.get("net_flow_yi") or 0) >= 3.0 or abs(b.get("nt_est_mid_yi") or 0) >= 2.0
            for b in p.get("group_blocks") or []
        )
        height = 490 if has_blocks or maintenance else (400 if is_health else 360)

        win = webview.create_window(
            title=win_title,
            html=_render_alert_html(p),
            js_api=actions,
            width=600,
            height=height,
            resizable=maintenance,
            text_select=maintenance,
            on_top=True,
            background_color="#F6F8FB",
        )
        actions._bind(win)
        webview.start(gui="edgechromium", debug=False)
    except Exception as e:
        logging.basicConfig(filename=str(log_dir / "alert.log"), level=logging.INFO)
        logging.exception("Alert pywebview failed, falling back to MessageBoxW: %s", e)
        _fallback_win32_box(p.get("title", "国家队动向提醒"), p.get("body", ""))


if __name__ == "__main__":
    if len(sys.argv) > 1:
        _run_alert_main(sys.argv[1])
