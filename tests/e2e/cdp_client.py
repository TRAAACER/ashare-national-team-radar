"""Lightweight headless Edge + Node v24 native WebSocket CDP driver for E2E browser tests."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

EDGE_CANDIDATES = [
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
]

_CDP_WORKER_MJS = r"""
import readline from "node:readline";

const wsUrl = process.argv[2];
if (!wsUrl) {
  console.error("Missing wsUrl");
  process.exit(2);
}

const ws = new WebSocket(wsUrl);
let nextCdpId = 1;
const pending = new Map();
const events = {
  exceptions: [],
  consoleErrors: [],
  httpErrors: [],
  loadingErrors: [],
};

function cdpCall(method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = nextCdpId++;
    pending.set(id, { resolve, reject });
    ws.send(JSON.stringify({ id, method, params }));
  });
}

ws.addEventListener("message", (ev) => {
  let msg;
  try {
    msg = JSON.parse(String(ev.data));
  } catch {
    return;
  }
  if (msg.id !== undefined) {
    const p = pending.get(msg.id);
    if (p) {
      pending.delete(msg.id);
      if (msg.error) {
        p.reject(new Error(msg.error.message || JSON.stringify(msg.error)));
      } else {
        p.resolve(msg.result || {});
      }
    }
    return;
  }
  if (msg.method === "Runtime.exceptionThrown") {
    const d = msg.params?.exceptionDetails || {};
    const exc = d.exception || {};
    events.exceptions.push({
      text: d.text || exc.description || exc.value || "Runtime.exceptionThrown",
      lineNumber: d.lineNumber,
      columnNumber: d.columnNumber,
      url: d.url || "",
    });
  } else if (msg.method === "Runtime.consoleAPICalled") {
    if (msg.params?.type === "error") {
      const args = (msg.params.args || []).map((a) =>
        a.value !== undefined ? String(a.value) : a.description || a.type || ""
      );
      events.consoleErrors.push(args.join(" "));
    }
  } else if (msg.method === "Network.responseReceived") {
    const resp = msg.params?.response || {};
    if (Number(resp.status) >= 400) {
      events.httpErrors.push({
        url: resp.url || "",
        status: Number(resp.status),
        statusText: resp.statusText || "",
      });
    }
  } else if (msg.method === "Network.loadingFailed") {
    if (!msg.params?.canceled) {
      events.loadingErrors.push({
        errorText: msg.params?.errorText || "loadingFailed",
        type: msg.params?.type || "",
      });
    }
  }
});

ws.addEventListener("error", (err) => {
  process.stdout.write(JSON.stringify({ id: 0, ok: false, error: String(err?.message || err) }) + "\n");
});

await new Promise((resolve, reject) => {
  ws.addEventListener("open", resolve, { once: true });
  ws.addEventListener("error", reject, { once: true });
});

await cdpCall("Page.enable");
await cdpCall("Runtime.enable");
await cdpCall("Network.enable");
await cdpCall("DOM.enable");

process.stdout.write(JSON.stringify({ ready: true }) + "\n");

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on("line", async (line) => {
  const trimmed = line.trim();
  if (!trimmed) return;
  let req;
  try {
    req = JSON.parse(trimmed);
  } catch (e) {
    process.stdout.write(JSON.stringify({ id: null, ok: false, error: String(e) }) + "\n");
    return;
  }
  const reqId = req.id;
  try {
    if (req.op === "cdp") {
      const result = await cdpCall(req.method, req.params || {});
      process.stdout.write(JSON.stringify({ id: reqId, ok: true, result }) + "\n");
    } else if (req.op === "get_events") {
      process.stdout.write(JSON.stringify({ id: reqId, ok: true, events }) + "\n");
    } else if (req.op === "clear_events") {
      events.exceptions.length = 0;
      events.consoleErrors.length = 0;
      events.httpErrors.length = 0;
      events.loadingErrors.length = 0;
      process.stdout.write(JSON.stringify({ id: reqId, ok: true }) + "\n");
    } else if (req.op === "close") {
      process.stdout.write(JSON.stringify({ id: reqId, ok: true }) + "\n");
      try { ws.close(); } catch {}
      process.exit(0);
    } else {
      process.stdout.write(JSON.stringify({ id: reqId, ok: false, error: `Unknown op: ${req.op}` }) + "\n");
    }
  } catch (e) {
    process.stdout.write(JSON.stringify({ id: reqId, ok: false, error: String(e?.message || e) }) + "\n");
  }
});
"""


def find_edge_executable() -> Path:
    configured = os.environ.get("EDGE_PATH")
    if configured:
        browser = Path(configured)
        if browser.is_file():
            return browser
        raise FileNotFoundError(f"Invalid EDGE_PATH: {configured}")
    for p in EDGE_CANDIDATES:
        if p.exists():
            return p
    for name in ("msedge", "msedge.exe", "chrome", "chrome.exe", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return Path(found)
    raise FileNotFoundError("Edge / Chrome / Chromium not found. Set EDGE_PATH.")


def find_node_executable() -> str:
    found = shutil.which("node")
    if not found:
        raise FileNotFoundError("Node.js (node) not found on PATH")
    return found


class EdgeCDPClient:
    """Persistent headless Edge + Node v24 CDP driver."""

    def __init__(self, *, user_data_dir: Path | None = None, window_size: str = "1440,900") -> None:
        self._owns_user_data_dir = user_data_dir is None
        self.user_data_dir = Path(user_data_dir) if user_data_dir else Path(tempfile.mkdtemp(prefix="gjdjk_edge_"))
        self.user_data_dir.mkdir(parents=True, exist_ok=True)
        self.window_size = window_size
        self._edge_proc: subprocess.Popen[bytes] | None = None
        self._node_proc: subprocess.Popen[str] | None = None
        self._req_id = 0
        self._closed = False

    def start(self) -> "EdgeCDPClient":
        edge_exe = find_edge_executable()
        node_exe = find_node_executable()

        cmd = [
            str(edge_exe),
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-extensions",
            f"--window-size={self.window_size}",
            "--remote-debugging-port=0",
            f"--user-data-dir={self.user_data_dir}",
            "about:blank",
        ]
        creationflags = 0x08000000 if os.name == "nt" else 0
        self._edge_proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )

        try:
            port_file = self.user_data_dir / "DevToolsActivePort"
            deadline = time.monotonic() + 15.0
            port: int | None = None
            last_port_err: OSError | None = None
            while time.monotonic() < deadline:
                if self._edge_proc.poll() is not None:
                    rc = self._edge_proc.returncode
                    raise RuntimeError(f"Headless Edge exited prematurely with code {rc}")
                try:
                    if port_file.exists():
                        lines = port_file.read_text(encoding="utf-8", errors="ignore").strip().splitlines()
                        if lines and lines[0].strip().isdigit():
                            port = int(lines[0].strip())
                            break
                except OSError as exc:
                    # Windows may raise PermissionError (sharing violation / AV lock) or
                    # FileNotFoundError while Edge is writing/replacing DevToolsActivePort.
                    last_port_err = exc
                time.sleep(0.05)
            if port is None:
                detail = f" (last OSError: {last_port_err})" if last_port_err else ""
                raise TimeoutError(f"Timed out waiting for Edge DevToolsActivePort{detail}")

            ws_url: str | None = None
            while time.monotonic() < deadline:
                if self._edge_proc.poll() is not None:
                    rc = self._edge_proc.returncode
                    raise RuntimeError(f"Headless Edge exited prematurely with code {rc}")
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2.0) as resp:
                        targets = json.loads(resp.read().decode("utf-8"))
                    page_targets = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
                    if page_targets:
                        ws_url = page_targets[0]["webSocketDebuggerUrl"]
                        break
                except Exception:
                    pass
                time.sleep(0.05)
            if not ws_url:
                raise TimeoutError("Timed out waiting for Edge page target webSocketDebuggerUrl")

            worker_path = self.user_data_dir / "_cdp_worker.mjs"
            worker_path.write_text(_CDP_WORKER_MJS, encoding="utf-8")

            self._node_proc = subprocess.Popen(
                [node_exe, str(worker_path), ws_url],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                bufsize=1,
                creationflags=creationflags,
            )
            assert self._node_proc.stdout is not None
            ready_line = self._node_proc.stdout.readline()
            if not ready_line:
                err = self._node_proc.stderr.read() if self._node_proc.stderr else ""
                raise RuntimeError(f"CDP Node worker failed to start: {err}")
            ready_msg = json.loads(ready_line)
            if not ready_msg.get("ready"):
                raise RuntimeError(f"CDP Node worker unexpected handshake: {ready_msg}")
            return self
        except BaseException:
            self.close()
            raise

    def _send_worker(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._closed or self._node_proc is None or self._node_proc.stdin is None or self._node_proc.stdout is None:
            raise RuntimeError("EdgeCDPClient is not running")
        self._req_id += 1
        req_id = self._req_id
        payload["id"] = req_id
        self._node_proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self._node_proc.stdin.flush()
        while True:
            line = self._node_proc.stdout.readline()
            if not line:
                err = self._node_proc.stderr.read() if self._node_proc.stderr else ""
                raise RuntimeError(f"CDP worker closed unexpectedly: {err}")
            msg = json.loads(line)
            if msg.get("id") == req_id:
                if not msg.get("ok"):
                    raise RuntimeError(f"CDP error: {msg.get('error')}")
                return msg

    def cdp(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._send_worker({"op": "cdp", "method": method, "params": params or {}}).get("result", {})

    def goto(self, url: str, timeout: float = 10.0) -> None:
        self.cdp("Page.navigate", {"url": url})
        self.wait_for("document.readyState === 'complete'", timeout=timeout)

    def reset_page(self) -> None:
        self.cdp("Page.navigate", {"url": "about:blank"})
        self.wait_for("document.readyState === 'complete'", timeout=5.0)
        self.clear_errors()

    def eval(self, js_expr: str) -> Any:
        res = self.cdp(
            "Runtime.evaluate",
            {
                "expression": js_expr,
                "returnByValue": True,
                "awaitPromise": True,
            },
        )
        if "exceptionDetails" in res:
            exc = res["exceptionDetails"]
            raise RuntimeError(f"JS evaluation error: {exc.get('text') or exc}")
        val_obj = res.get("result") or {}
        if val_obj.get("type") == "undefined":
            return None
        if "value" in val_obj:
            return val_obj["value"]
        return val_obj.get("description")

    def wait_for(self, js_expr: str, timeout: float = 8.0, interval: float = 0.08) -> Any:
        deadline = time.monotonic() + timeout
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            try:
                val = self.eval(js_expr)
                if val:
                    return val
                last_err = None
            except Exception as e:
                last_err = e
            time.sleep(interval)
        extra = f" (last error: {last_err})" if last_err else ""
        raise TimeoutError(f"Timed out after {timeout}s waiting for: {js_expr}{extra}")

    def click(self, selector: str) -> None:
        sel_json = json.dumps(selector)
        found = self.eval(
            f"""(() => {{
                const el = document.querySelector({sel_json});
                if (!el) return "MISSING";
                if (el.disabled) return "DISABLED";
                el.scrollIntoView({{ block: "center", inline: "center" }});
                el.click();
                return "OK";
            }})()"""
        )
        if found == "MISSING":
            raise AssertionError(f"Element not found for click: {selector}")
        if found == "DISABLED":
            raise AssertionError(f"Element is disabled for click: {selector}")

    def fill(self, selector: str, value: str) -> None:
        sel_json = json.dumps(selector)
        val_json = json.dumps(value)
        res = self.eval(
            f"""(() => {{
                const el = document.querySelector({sel_json});
                if (!el) return "MISSING";
                el.focus();
                el.value = {val_json};
                el.dispatchEvent(new Event("input", {{ bubbles: true }}));
                el.dispatchEvent(new Event("change", {{ bubbles: true }}));
                return "OK";
            }})()"""
        )
        if res == "MISSING":
            raise AssertionError(f"Element not found for fill: {selector}")

    def select(self, selector: str, value: str) -> None:
        sel_json = json.dumps(selector)
        val_json = json.dumps(value)
        res = self.eval(
            f"""(() => {{
                const el = document.querySelector({sel_json});
                if (!el) return "MISSING";
                const opts = Array.from(el.options || []).map(o => o.value);
                if (!opts.includes({val_json})) return "NO_OPTION:" + opts.join(",");
                el.value = {val_json};
                el.dispatchEvent(new Event("change", {{ bubbles: true }}));
                return "OK";
            }})()"""
        )
        if res == "MISSING":
            raise AssertionError(f"Element not found for select: {selector}")
        if isinstance(res, str) and res.startswith("NO_OPTION:"):
            raise AssertionError(f"Option {value!r} not found in {selector}; available={res[10:]}")

    def text(self, selector: str) -> str:
        sel_json = json.dumps(selector)
        res = self.eval(
            f"""(() => {{
                const el = document.querySelector({sel_json});
                if (!el) return null;
                return (el.innerText !== undefined && el.innerText !== "" ? el.innerText : el.textContent) || "";
            }})()"""
        )
        if res is None:
            raise AssertionError(f"Element not found for text: {selector}")
        return str(res).strip()

    def is_visible(self, selector: str) -> bool:
        sel_json = json.dumps(selector)
        return bool(
            self.eval(
                f"""(() => {{
                    const el = document.querySelector({sel_json});
                    if (!el) return false;
                    if (el.classList.contains("hidden")) return false;
                    const st = window.getComputedStyle(el);
                    if (st.display === "none" || st.visibility === "hidden" || Number(st.opacity) === 0) return false;
                    if (el.getClientRects().length === 0) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                }})()"""
            )
        )

    def exists(self, selector: str) -> bool:
        sel_json = json.dumps(selector)
        return bool(self.eval(f"document.querySelector({sel_json}) !== null"))

    def clear_errors(self) -> None:
        self._send_worker({"op": "clear_events"})

    def get_events(self) -> dict[str, list[Any]]:
        return self._send_worker({"op": "get_events"}).get("events", {})

    def assert_no_errors(
        self,
        *,
        ignore_http_statuses: set[int] | None = None,
        ignore_url_substrings: tuple[str, ...] = ("favicon.ico",),
    ) -> None:
        ev = self.get_events()
        exceptions = ev.get("exceptions") or []
        console_errs = ev.get("consoleErrors") or []
        http_errs = [
            e
            for e in (ev.get("httpErrors") or [])
            if (ignore_http_statuses is None or e.get("status") not in ignore_http_statuses)
            and not any(sub in str(e.get("url") or "") for sub in ignore_url_substrings)
        ]
        loading_errs = ev.get("loadingErrors") or []
        problems: list[str] = []
        if exceptions:
            problems.append(f"JS exceptions: {exceptions}")
        if console_errs:
            problems.append(f"Console errors: {console_errs}")
        if http_errs:
            problems.append(f"HTTP >=400 errors: {http_errs}")
        if loading_errs:
            problems.append(f"Network loading failures: {loading_errs}")
        assert not problems, " | ".join(problems)

    def close(self) -> None:
        if self._closed:
            return
        node_proc = self._node_proc
        try:
            if node_proc is not None and node_proc.poll() is None:
                try:
                    self._send_worker({"op": "close"})
                except Exception:
                    pass
                try:
                    node_proc.wait(timeout=2.0)
                except Exception:
                    try:
                        node_proc.kill()
                    except Exception:
                        pass
                    try:
                        node_proc.wait(timeout=2.0)
                    except Exception:
                        pass
            if node_proc is not None:
                for stream in (node_proc.stdin, node_proc.stdout, node_proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass
        finally:
            self._closed = True
            self._node_proc = None

        edge_proc = self._edge_proc
        if edge_proc is not None and edge_proc.poll() is None:
            try:
                edge_proc.terminate()
                edge_proc.wait(timeout=4.0)
            except Exception:
                try:
                    edge_proc.kill()
                    edge_proc.wait(timeout=2.0)
                except Exception:
                    pass
            if os.name == "nt" and edge_proc.poll() is None:
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(edge_proc.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5.0,
                        creationflags=0x08000000,
                    )
                except Exception:
                    pass
        self._edge_proc = None

        def _handle_remove_readonly(func: Any, path: str, exc: BaseException) -> None:
            if isinstance(exc, PermissionError):
                try:
                    os.chmod(path, stat.S_IWRITE)
                    func(path)
                    return
                except OSError:
                    pass
            raise exc

        if self._owns_user_data_dir and self.user_data_dir.exists():
            for _ in range(8):
                try:
                    shutil.rmtree(self.user_data_dir, ignore_errors=False, onexc=_handle_remove_readonly)
                    break
                except Exception:
                    time.sleep(0.15)
            else:
                shutil.rmtree(self.user_data_dir, ignore_errors=True)
