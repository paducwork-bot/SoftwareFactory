#!/usr/bin/env python3
"""
Pure-Python Chrome DevTools Protocol (CDP) Tab Driver for Black-Box Web QA.
===========================================================================
Zero external dependencies (Python 3 stdlib only). Built natively on top of
SoftwareFactory's `ManagedChromeSession` (`shared/libs/chrome-manager/chrome_session.py`):
  - Enforces centralized `WD_BLACK` Chrome profiles (`--use-mock-keychain`, `--profile-directory=Default`)
  - Attach-first CDP reuse (never kills an already-open user browser)
  - Supports BOTH persistent profile tabs AND isolated incognito contexts (`Target.createBrowserContext`)
  - Captures real-time Console errors, JS exceptions, HTTP >=400 network failures (redacted),
    and PNG screenshots
  - Dispatches real Blink mouse/keyboard/insertText events for reliable React/Next.js/Vue SPA interaction
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .account_vault import get_sf_root, sanitize_url_for_log
from .dom_inspector import (
    INSPECT_PAGE_JS,
    build_clear_input_js,
    build_element_center_js,
    build_find_text_selector_js,
    build_set_checkbox_js,
    build_set_input_value_js,
    build_verify_input_value_js,
)

_SF_ROOT = get_sf_root()
for _extra_dir in (
    str(_SF_ROOT / "shared" / "libs" / "chrome-manager"),
    str(_SF_ROOT / "scripts"),
):
    if _extra_dir not in sys.path:
        sys.path.insert(0, _extra_dir)

import chrome_profiles as cp  # noqa: E402
from chrome_session import ManagedChromeSession, PacingController  # noqa: E402

_MAX_WS_FRAME_BYTES = 64 * 1024 * 1024

_KEY_DEFINITIONS: dict[str, dict[str, Any]] = {
    "Enter": {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13, "text": "\r"},
    "Escape": {"key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27, "nativeVirtualKeyCode": 27},
    "Tab": {"key": "Tab", "code": "Tab", "windowsVirtualKeyCode": 9, "nativeVirtualKeyCode": 9},
    "Backspace": {"key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8, "nativeVirtualKeyCode": 8},
    "ArrowDown": {"key": "ArrowDown", "code": "ArrowDown", "windowsVirtualKeyCode": 40, "nativeVirtualKeyCode": 40},
    "ArrowUp": {"key": "ArrowUp", "code": "ArrowUp", "windowsVirtualKeyCode": 38, "nativeVirtualKeyCode": 38},
    "Space": {"key": " ", "code": "Space", "windowsVirtualKeyCode": 32, "nativeVirtualKeyCode": 32, "text": " "},
}


def _xor_mask(payload: bytes, mask: bytes) -> bytes:
    if not payload:
        return b""
    m = (mask * ((len(payload) // 4) + 1))[: len(payload)]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(m, "big")).to_bytes(len(payload), "big")


class LoopbackWSClient:
    """Thread-safe RFC 6455 WebSocket client restricted strictly to 127.0.0.1 / localhost."""

    def __init__(self, ws_url: str, timeout: float = 12.0):
        u = urlparse(ws_url)
        if u.scheme != "ws" or u.hostname not in ("127.0.0.1", "localhost"):
            raise ValueError(f"Only loopback ws:// CDP URLs are allowed (got {ws_url!r})")
        self.host = "127.0.0.1"
        self.port = u.port or 80
        self.path = u.path + (f"?{u.query}" if u.query else "")
        self._sock = socket.create_connection((self.host, self.port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._send_lock = threading.Lock()
        self._closed = False
        self._rx_buf = bytearray()
        try:
            self._handshake()
            self._sock.settimeout(None)
        except Exception:
            self.close()
            raise

    def _handshake(self) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        req = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._sock.sendall(req)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket handshake closed unexpectedly")
            buf += chunk
            if len(buf) > 65536:
                raise ConnectionError("WebSocket handshake response too large")
        head, leftover = buf.split(b"\r\n\r\n", 1)
        lines = head.split(b"\r\n")
        if b" 101 " not in lines[0]:
            raise ConnectionError(f"WebSocket handshake failed: {lines[0].decode('latin1', errors='ignore')}")
        accept = ""
        for line in lines[1:]:
            if b":" in line:
                hk, hv = line.split(b":", 1)
                if hk.strip().lower() == b"sec-websocket-accept":
                    accept = hv.strip().decode("latin1", errors="ignore")
                    break
        if accept != expected:
            raise ConnectionError("WebSocket Sec-WebSocket-Accept mismatch")
        self._rx_buf = bytearray(leftover)

    def _recv_exact(self, n: int) -> bytes:
        while len(self._rx_buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._rx_buf)))
            if not chunk:
                raise ConnectionError("WebSocket closed")
            self._rx_buf.extend(chunk)
        out = bytes(self._rx_buf[:n])
        del self._rx_buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = _xor_mask(payload, mask)
        with self._send_lock:
            if self._closed:
                raise ConnectionError("WebSocket already closed")
            self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self) -> str | None:
        chunks: list[bytes] = []
        total = 0
        expect_cont = False
        while True:
            b1, b2 = self._recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            if length > _MAX_WS_FRAME_BYTES:
                self.close()
                raise ConnectionError("WebSocket frame exceeds 64 MiB limit")
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if masked:
                payload = _xor_mask(payload, mask_key)

            if opcode == 0x8:
                self.close()
                return None
            if opcode == 0x9:
                try:
                    self._send_frame(0xA, payload)
                except Exception:
                    pass
                continue
            if opcode == 0xA:
                continue
            if opcode not in (0x0, 0x1):
                self.close()
                raise ConnectionError(f"Unsupported WebSocket opcode 0x{opcode:x}")
            if expect_cont and opcode != 0x0:
                self.close()
                raise ConnectionError("Expected continuation frame")
            if not expect_cont and opcode == 0x0:
                self.close()
                raise ConnectionError("Unexpected continuation frame")
            total += len(payload)
            if total > _MAX_WS_FRAME_BYTES:
                self.close()
                raise ConnectionError("Fragmented message exceeds limit")
            chunks.append(payload)
            if fin:
                return b"".join(chunks).decode("utf-8", errors="replace")
            expect_cont = True

    def close(self) -> None:
        with self._send_lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                self._sock.close()
            except Exception:
                pass


class CDPSession:
    """Thread-safe CDP JSON-RPC client with async event callback dispatching."""

    def __init__(self, ws_url: str, on_event: Callable[[str, dict[str, Any]], None] | None = None):
        self._ws = LoopbackWSClient(ws_url)
        self._on_event = on_event
        self._lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self._alive = True
        self._reader = threading.Thread(target=self._read_loop, daemon=True, name="WebQACDPReader")
        self._reader.start()

    def _read_loop(self) -> None:
        try:
            while self._alive:
                raw = self._ws.recv_text()
                if raw is None:
                    break
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if "id" in msg:
                    mid = int(msg["id"])
                    with self._lock:
                        slot = self._pending.pop(mid, None)
                    if slot is not None:
                        ev, box = slot
                        box["msg"] = msg
                        ev.set()
                elif "method" in msg and self._on_event:
                    try:
                        self._on_event(str(msg["method"]), msg.get("params") or {})
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            with self._lock:
                self._alive = False
                for ev, box in self._pending.values():
                    box["error"] = "CDP connection closed"
                    ev.set()
                self._pending.clear()
            self._ws.close()

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
        ev = threading.Event()
        box: dict[str, Any] = {}
        with self._lock:
            if not self._alive:
                raise RuntimeError("CDP session is closed")
            mid = self._next_id
            self._next_id += 1
            self._pending[mid] = (ev, box)
        payload: dict[str, Any] = {"id": mid, "method": method}
        if params is not None:
            payload["params"] = params
        try:
            self._ws.send_text(json.dumps(payload))
        except Exception:
            with self._lock:
                self._pending.pop(mid, None)
            raise
        if not ev.wait(timeout):
            with self._lock:
                self._pending.pop(mid, None)
            raise TimeoutError(f"CDP command timed out: {method}")
        if "error" in box:
            raise RuntimeError(box["error"])
        msg = box.get("msg") or {}
        if "error" in msg:
            err = msg["error"]
            raise RuntimeError(err.get("message") if isinstance(err, dict) else str(err))
        return msg.get("result") or {}

    def close(self) -> None:
        with self._lock:
            self._alive = False
        self._ws.close()


class TelemetryRecorder:
    """Thread-safe recorder for live browser console errors, JS exceptions, and network telemetry."""

    _STREAMING_TYPES = frozenset({"WebSocket", "EventSource"})

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.console_errors: list[dict[str, Any]] = []
        self.console_warnings: list[dict[str, Any]] = []
        self.page_exceptions: list[dict[str, Any]] = []
        self.network_errors: list[dict[str, Any]] = []
        self.api_responses: list[dict[str, Any]] = []
        self._requests: dict[str, dict[str, Any]] = {}
        self._inflight: set[str] = set()
        self.last_network_activity_ts: float = time.monotonic()

    def on_cdp_event(self, method: str, params: dict[str, Any]) -> None:
        now = time.monotonic()
        with self._lock:
            if method == "Runtime.consoleAPICalled":
                ctype = str(params.get("type") or "")
                args = params.get("args") or []
                parts = []
                for a in args:
                    if not isinstance(a, dict):
                        continue
                    if "value" in a:
                        parts.append(str(a["value"]))
                    elif "description" in a:
                        parts.append(str(a["description"]))
                text = " ".join(parts).strip()[:500]
                if ctype == "error" and text:
                    self.console_errors.append({"ts": round(now, 3), "text": text})
                elif ctype == "warning" and text:
                    self.console_warnings.append({"ts": round(now, 3), "text": text})

            elif method == "Runtime.exceptionThrown":
                details = params.get("exceptionDetails") or {}
                exc = details.get("exception") or {}
                text = str(exc.get("description") or details.get("text") or "Uncaught exception")[:500]
                self.page_exceptions.append({
                    "ts": round(now, 3),
                    "text": text,
                    "url": sanitize_url_for_log(str(details.get("url") or "")),
                    "line": details.get("lineNumber"),
                })

            elif method == "Network.requestWillBeSent":
                req_id = str(params.get("requestId") or "")
                req = params.get("request") or {}
                rtype = str(params.get("type") or "")
                url = sanitize_url_for_log(str(req.get("url") or ""))
                if req_id:
                    self._requests[req_id] = {
                        "method": str(req.get("method") or "GET"),
                        "url": url,
                        "type": rtype,
                    }
                    if rtype not in self._STREAMING_TYPES and url.startswith(("http://", "https://")):
                        self._inflight.add(req_id)
                        self.last_network_activity_ts = now

            elif method == "Network.responseReceived":
                req_id = str(params.get("requestId") or "")
                resp = params.get("response") or {}
                status = int(resp.get("status") or 0)
                rtype = str(params.get("type") or "")
                req_info = self._requests.get(req_id) or {}
                url = sanitize_url_for_log(str(resp.get("url") or req_info.get("url") or ""))
                http_method = str(req_info.get("method") or "GET")
                mime = str(resp.get("mimeType") or "")
                self._inflight.discard(req_id)
                self.last_network_activity_ts = now

                if rtype in ("Fetch", "XHR") or http_method in ("POST", "PUT", "PATCH", "DELETE") or "json" in mime:
                    self.api_responses.append({
                        "ts": round(now, 3),
                        "method": http_method,
                        "url": url,
                        "status": status,
                        "status_text": str(resp.get("statusText") or ""),
                        "mime_type": mime,
                    })
                    if len(self.api_responses) > 250:
                        self.api_responses = self.api_responses[-250:]

                if status >= 400:
                    self.network_errors.append({
                        "ts": round(now, 3),
                        "method": http_method,
                        "url": url,
                        "status": status,
                        "status_text": str(resp.get("statusText") or ""),
                        "type": rtype,
                    })

            elif method == "Network.loadingFinished":
                req_id = str(params.get("requestId") or "")
                self._inflight.discard(req_id)
                self.last_network_activity_ts = now

            elif method == "Network.loadingFailed":
                req_id = str(params.get("requestId") or "")
                req_info = self._requests.get(req_id) or {}
                self._inflight.discard(req_id)
                self.last_network_activity_ts = now
                if not params.get("canceled"):
                    self.network_errors.append({
                        "ts": round(now, 3),
                        "method": str(req_info.get("method") or "GET"),
                        "url": str(req_info.get("url") or ""),
                        "status": 0,
                        "status_text": str(params.get("errorText") or "loading_failed"),
                        "type": str(req_info.get("type") or ""),
                    })

    def inflight_count(self) -> int:
        with self._lock:
            return len(self._inflight)

    def marker(self) -> dict[str, int]:
        with self._lock:
            return {
                "console_errors": len(self.console_errors),
                "page_exceptions": len(self.page_exceptions),
                "network_errors": len(self.network_errors),
                "api_responses": len(self.api_responses),
            }

    def delta_since(self, mark: dict[str, int]) -> dict[str, list[dict[str, Any]]]:
        with self._lock:
            return {
                "console_errors": list(self.console_errors[mark.get("console_errors", 0) :]),
                "page_exceptions": list(self.page_exceptions[mark.get("page_exceptions", 0) :]),
                "network_errors": list(self.network_errors[mark.get("network_errors", 0) :]),
                "api_responses": list(self.api_responses[mark.get("api_responses", 0) :]),
            }

    def export(self) -> dict[str, Any]:
        with self._lock:
            return {
                "console_errors": list(self.console_errors),
                "console_warnings": list(self.console_warnings[-50:]),
                "page_exceptions": list(self.page_exceptions),
                "network_errors": list(self.network_errors),
                "api_responses": list(self.api_responses[-100:]),
            }


def resolve_default_qa_profile(sf_root: Path | None = None, preferred: str | None = None) -> str:
    """Pick explicit profile if given, else factory `default_profile` (if registered), else `web-qa`/`shared`."""
    root = get_sf_root(sf_root)
    manifest = cp.parse_chrome_profiles_manifest(root)
    profiles = manifest.get("profiles") or {}
    if preferred and preferred.strip():
        return preferred.strip()
    default_prof = str(manifest.get("default_profile") or "").strip()
    if default_prof and default_prof in profiles:
        return default_prof
    if "web-qa" in profiles:
        return "web-qa"
    return default_prof or "shared"


class AuxCDPTab:
    """Lightweight context-managed auxiliary CDP tab (for OAuth popups or temporary Chrome Gmail checks)."""

    def __init__(
        self,
        *,
        browser_ws: str,
        target_id: str,
        page_ws: str,
        close_on_exit: bool = True,
    ):
        self._browser_ws = browser_ws
        self.target_id = target_id
        self._page_ws = page_ws
        self._close_on_exit = close_on_exit
        self._cdp: CDPSession | None = None

    def __enter__(self) -> "AuxCDPTab":
        try:
            self._cdp = CDPSession(self._page_ws)
            self._cdp.call("Page.enable")
            self._cdp.call("Runtime.enable")
            self._cdp.call("DOM.enable")
            return self
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._cdp is not None:
            try:
                self._cdp.close()
            except Exception:
                pass
            self._cdp = None
        if self._close_on_exit and self.target_id:
            try:
                cp.cdp_call(self._browser_ws, "Target.closeTarget", {"targetId": self.target_id})
            except Exception:
                pass

    def _require(self) -> CDPSession:
        if self._cdp is None:
            raise RuntimeError("AuxCDPTab is closed")
        return self._cdp

    def eval_js(self, expression: str, *, timeout: float = 12.0) -> Any:
        res = self._require().call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True, "userGesture": True},
            timeout=timeout,
        )
        if "exceptionDetails" in res:
            details = res["exceptionDetails"]
            exc = details.get("exception") or {}
            raise RuntimeError(f"Aux tab JS error: {exc.get('description') or details.get('text')}")
        return (res.get("result") or {}).get("value")

    def goto(self, url: str, *, timeout: float = 20.0) -> None:
        self._require().call("Page.navigate", {"url": url}, timeout=timeout)
        self.wait_ready(timeout=min(12.0, timeout))

    def wait_ready(self, *, timeout: float = 12.0) -> None:
        deadline = time.monotonic() + max(0.5, float(timeout))
        while time.monotonic() < deadline:
            try:
                if self.eval_js("document.readyState", timeout=3.0) == "complete":
                    return
            except Exception:
                pass
            time.sleep(0.2)

    def get_url(self) -> str:
        try:
            return str(self.eval_js("window.location.href", timeout=3.0) or "")
        except Exception:
            return ""

    def click_at(self, x: float, y: float) -> None:
        cdp = self._require()
        fx, fy = float(x), float(y)
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": fx, "y": fy})
        cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": fx, "y": fy, "button": "left", "clickCount": 1})
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": fx, "y": fy, "button": "left", "clickCount": 1})

    def click_selector(self, selector: str) -> dict[str, Any]:
        info = self.eval_js(build_element_center_js(selector))
        if not isinstance(info, dict) or not info.get("found"):
            return {"ok": False, "selector": selector, "reason": "not_found"}
        if info.get("visible"):
            self.click_at(info["x"], info["y"])
        else:
            self.eval_js(f"document.querySelector({json.dumps(selector)})?.click()")
        return {"ok": True, "selector": selector, "text": info.get("text", "")}


class ChromeTabDriver:
    """
    Context-managed Chrome tab controller using SoftwareFactory's ManagedChromeSession.
    Supports persistent profile tabs OR clean isolated incognito contexts (`fresh_context=True`).
    """

    def __init__(
        self,
        *,
        profile: str | None = None,
        sf_root: Path | None = None,
        fresh_context: bool = False,
        keep_open: bool = False,
        new_window: bool | None = None,
        viewport: tuple[int, int] | None = None,
        ready_timeout: float = 25.0,
    ):
        self.sf_root = get_sf_root(sf_root)
        self.profile = resolve_default_qa_profile(self.sf_root, profile)
        self.fresh_context = bool(fresh_context)
        self.keep_open = bool(keep_open)
        self.new_window = new_window
        self.viewport = viewport
        self.ready_timeout = float(ready_timeout)

        self._chrome_session: ManagedChromeSession | None = None
        self._browser_context_id: str | None = None
        self._target_id: str | None = None
        self._window_id: int | None = None
        self._reused_existing_tab: bool = False
        self._cdp: CDPSession | None = None
        self.telemetry = TelemetryRecorder()

    @property
    def pacing(self) -> PacingController:
        if self._chrome_session is None:
            return PacingController()
        return self._chrome_session.pacing

    def _find_page_ws_url(self, debug_port: int, target_id: str, timeout: float = 10.0) -> str:
        deadline = time.monotonic() + timeout
        expected_url = f"ws://127.0.0.1:{debug_port}/devtools/page/{target_id}"
        while time.monotonic() < deadline:
            for item in cp.list_cdp_targets(debug_port):
                if item.get("id") == target_id and item.get("webSocketDebuggerUrl") == expected_url:
                    return expected_url
            time.sleep(0.15)
        raise RuntimeError(f"Could not find page WebSocketDebuggerUrl for target {target_id} on port {debug_port}")

    def __enter__(self) -> "ChromeTabDriver":
        self._chrome_session = ManagedChromeSession(
            self.profile,
            sf_root=self.sf_root,
            ready_timeout=self.ready_timeout,
            # A failed setup must not pin the browser or publish an unusable idle tab.
            keep_open=False,
        )
        self._target_id = self._browser_context_id = self._window_id = None
        self._chrome_session.__enter__()
        try:
            browser_ws = self._chrome_session.ws_url
            if self.fresh_context:
                # NOTE: Must NOT pass disposeOnDetach=True over a one-shot cp.cdp_call WS,
                # otherwise Chrome disposes the context as soon as that WS closes!
                # `_cleanup()` explicitly calls `Target.disposeBrowserContext` when done.
                ctx = cp.cdp_call(browser_ws, "Target.createBrowserContext", {})
                ctx_id = str((ctx or {}).get("browserContextId") or "")
                if not ctx_id:
                    raise RuntimeError("CDP Target.createBrowserContext returned no browserContextId")
                self._browser_context_id = ctx_id

            acquired = self._chrome_session.acquire_task_target(
                "about:blank",
                new_window=self.new_window,
                allow_reuse_idle_tab=not self.fresh_context,
                browser_context_id=self._browser_context_id,
                track_for_close=False,
            )
            tid = str(acquired.get("target_id") or "")
            if not tid:
                raise RuntimeError("CDP Target.createTarget failed to open tab")
            self._target_id = tid
            self._reused_existing_tab = bool(acquired.get("reused_tab"))
            if acquired.get("window_id") is not None:
                self._window_id = int(acquired["window_id"])
            # Resize only windows we opened. Existing windows keep their size and fullscreen state.
            try:
                cp.cdp_call(browser_ws, "Target.activateTarget", {"targetId": tid})
                win_id = self._window_id
                if win_id is None:
                    win_info = cp.cdp_call(browser_ws, "Browser.getWindowForTarget", {"targetId": tid})
                    raw_wid = (win_info or {}).get("windowId")
                    if raw_wid is not None:
                        win_id = int(raw_wid)
                        self._window_id = win_id
                if win_id is not None and (self._chrome_session.owned or acquired.get("new_window")):
                    w, h = self.viewport or (1440, 900)
                    cp.cdp_call(
                        browser_ws,
                        "Browser.setWindowBounds",
                        {"windowId": int(win_id), "bounds": {"width": int(w), "height": int(h), "windowState": "normal"}},
                    )
            except Exception:
                pass

            page_ws = self._find_page_ws_url(self._chrome_session.debug_port, tid)
            self._cdp = CDPSession(page_ws, on_event=self.telemetry.on_cdp_event)
            self._cdp.call("Page.enable")
            self._cdp.call("Runtime.enable")
            self._cdp.call("Network.enable")
            self._cdp.call("DOM.enable")
            if self.viewport:
                w, h = self.viewport
                self._cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": int(w), "height": int(h), "deviceScaleFactor": 1, "mobile": False},
                )
            self._chrome_session.keep_open = self.keep_open
            return self
        except BaseException as exc:
            self._cleanup(setup_failed=True, original_error=exc)
            raise

    def _cleanup(self, *, setup_failed: bool = False, original_error: BaseException | None = None) -> None:
        if self._cdp is not None:
            try:
                self._cdp.close()
            except Exception:
                pass
            self._cdp = None

        if self._chrome_session is not None:
            browser_ws = self._chrome_session.ws_url
            keep_open = self.keep_open and not setup_failed
            if self._target_id and keep_open and not self.fresh_context:
                self._chrome_session.mark_window_reusable_on_exit(
                    window_id=self._window_id,
                    target_id=self._target_id,
                    reusable_tab=True,
                )
            if self._target_id and not keep_open and not (setup_failed and self._reused_existing_tab):
                try:
                    cp.cdp_call(browser_ws, "Target.closeTarget", {"targetId": self._target_id})
                except Exception:
                    pass
                self._target_id = None
            if self._browser_context_id and not keep_open:
                try:
                    cp.cdp_call(browser_ws, "Target.disposeBrowserContext", {"browserContextId": self._browser_context_id})
                except Exception:
                    pass
                self._browser_context_id = None
            session, self._chrome_session = self._chrome_session, None
            try:
                session.__exit__(None, None, None)
            except Exception as cleanup_error:
                if original_error is None:
                    raise
                original_error.add_note(f"Chrome cleanup failed: {cleanup_error}")

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._cleanup(original_error=exc)

    def _require_cdp(self) -> CDPSession:
        if self._cdp is None:
            raise RuntimeError("ChromeTabDriver is not active (use inside `with ChromeTabDriver(...)`)")
        return self._cdp

    def eval_js(self, expression: str, *, timeout: float = 15.0) -> Any:
        cdp = self._require_cdp()
        res = cdp.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": True,
                "userGesture": True,
            },
            timeout=timeout,
        )
        if "exceptionDetails" in res:
            details = res["exceptionDetails"]
            exc = details.get("exception") or {}
            raise RuntimeError(f"JS evaluation error: {exc.get('description') or details.get('text')}")
        return (res.get("result") or {}).get("value")

    def wait_settled(self, *, idle_ms: int = 900, max_wait: float = 8.0) -> None:
        """Wait for document.readyState==='complete' and short network/SPA quiet window (stream-safe)."""
        deadline = time.monotonic() + max(0.5, float(max_wait))
        idle_s = max(0.15, float(idle_ms) / 1000.0)
        # First wait for document ready
        while time.monotonic() < deadline:
            try:
                ready = self.eval_js("document.readyState", timeout=3.0)
                if ready == "complete":
                    break
            except Exception:
                pass
            time.sleep(0.15)

        # Then allow SPA hydration & non-streaming API calls to settle
        settle_start = time.monotonic()
        while time.monotonic() < deadline:
            now = time.monotonic()
            quiet_for = now - self.telemetry.last_network_activity_ts
            if self.telemetry.inflight_count() == 0 and quiet_for >= idle_s and (now - settle_start) >= 0.45:
                return
            time.sleep(0.15)

    def goto(self, url: str, *, timeout: float = 25.0, settle_ms: int = 1000) -> dict[str, Any]:
        cdp = self._require_cdp()
        res = cdp.call("Page.navigate", {"url": url}, timeout=timeout)
        if res.get("errorText"):
            raise RuntimeError(f"Navigation error for {url}: {res['errorText']}")
        time.sleep(0.4)
        self.wait_settled(idle_ms=settle_ms, max_wait=min(10.0, timeout))
        return res

    def reload(self, *, timeout: float = 20.0, settle_ms: int = 1000) -> None:
        cdp = self._require_cdp()
        cdp.call("Page.reload", {"ignoreCache": False}, timeout=timeout)
        time.sleep(0.4)
        self.wait_settled(idle_ms=settle_ms, max_wait=min(10.0, timeout))

    def inspect_page(self) -> dict[str, Any]:
        data = self.eval_js(INSPECT_PAGE_JS, timeout=15.0)
        if not isinstance(data, dict):
            raise RuntimeError("DOM inspection returned unexpected non-dict result")
        return data

    def get_cookie_names(self) -> list[str]:
        """Return ONLY sorted cookie names (NEVER cookie values!) for auth state diagnostics."""
        cdp = self._require_cdp()
        res = cdp.call("Network.getCookies")
        cookies = res.get("cookies") or []
        names = sorted({str(c.get("name") or "") for c in cookies if isinstance(c, dict) and c.get("name")})
        return names

    def click_at(self, x: float, y: float) -> None:
        cdp = self._require_cdp()
        fx, fy = float(x), float(y)
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": fx, "y": fy})
        cdp.call(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": fx, "y": fy, "button": "left", "clickCount": 1},
        )
        cdp.call(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": fx, "y": fy, "button": "left", "clickCount": 1},
        )

    def click_selector(self, selector: str) -> dict[str, Any]:
        info = self.eval_js(build_element_center_js(selector))
        if not isinstance(info, dict) or not info.get("found"):
            return {"ok": False, "selector": selector, "reason": "not_found"}
        if info.get("visible"):
            self.click_at(info["x"], info["y"])
        else:
            # Fallback JS click if scrolled/zero-box custom element
            self.eval_js(f"document.querySelector({json.dumps(selector)})?.click()")
        return {"ok": True, "selector": selector, "text": info.get("text", "")}

    def click_text(self, text: str, *, exact: bool = False) -> dict[str, Any]:
        hit = self.eval_js(build_find_text_selector_js(text, exact=exact))
        if not isinstance(hit, dict) or "x" not in hit:
            return {"ok": False, "text": text, "reason": "not_found"}
        self.click_at(hit["x"], hit["y"])
        return {"ok": True, "text": hit.get("text", text), "tag": hit.get("tag", "")}

    def fill_selector(self, selector: str, value: str) -> dict[str, Any]:
        """Fill input via real focus + CDP Input.insertText with React/Vue native setter verification."""
        info = self.eval_js(build_element_center_js(selector))
        if not isinstance(info, dict) or not info.get("found"):
            return {"ok": False, "selector": selector, "reason": "not_found"}
        if info.get("visible"):
            self.click_at(info["x"], info["y"])
        self.eval_js(build_clear_input_js(selector))
        cdp = self._require_cdp()
        if value:
            cdp.call("Input.insertText", {"text": value})
        verify = self.eval_js(build_verify_input_value_js(selector, value))
        if not (isinstance(verify, dict) and verify.get("matches")):
            # Fallback to React/Vue native setter + input/change events
            self.eval_js(build_set_input_value_js(selector, value))
            verify = self.eval_js(build_verify_input_value_js(selector, value))
        return {
            "ok": bool(isinstance(verify, dict) and verify.get("matches")),
            "selector": selector,
        }

    def set_checkbox(self, selector: str, checked: bool = True) -> dict[str, Any]:
        res = self.eval_js(build_set_checkbox_js(selector, checked=checked))
        return res if isinstance(res, dict) else {"ok": False}

    def select_option(self, selector: str, value: str) -> dict[str, Any]:
        """Select a native `<select>` option via React/Vue-safe native setter + change event."""
        res = self.eval_js(build_set_input_value_js(selector, value))
        if isinstance(res, dict) and res.get("ok"):
            return {"ok": True, "selector": selector, "value": value}
        return {"ok": False, "selector": selector, "value": value}

    def press_key(self, key_name: str) -> None:
        cdp = self._require_cdp()
        spec = _KEY_DEFINITIONS.get(key_name)
        if spec:
            down = {"type": "keyDown", **spec}
            up = {"type": "keyUp", "key": spec["key"], "code": spec["code"], "windowsVirtualKeyCode": spec["windowsVirtualKeyCode"]}
            cdp.call("Input.dispatchKeyEvent", down)
            cdp.call("Input.dispatchKeyEvent", up)
        else:
            cdp.call("Input.insertText", {"text": key_name})

    def screenshot(self, path: Path) -> str:
        cdp = self._require_cdp()
        path.parent.mkdir(parents=True, exist_ok=True)
        res = cdp.call("Page.captureScreenshot", {"format": "png", "fromSurface": True}, timeout=20.0)
        b64 = str(res.get("data") or "")
        if not b64:
            raise RuntimeError("Page.captureScreenshot returned empty image data")
        path.write_bytes(base64.b64decode(b64))
        return str(path)

    def get_current_url(self) -> str:
        try:
            return str(self.eval_js("window.location.href", timeout=4.0) or "")
        except Exception:
            return ""

    def list_targets(self) -> list[dict[str, Any]]:
        """List all open Chrome page targets on this CDP debug port."""
        if self._chrome_session is None:
            return []
        return cp.list_cdp_targets(self._chrome_session.debug_port, timeout=3.0)

    def open_auxiliary_tab(self, url: str = "about:blank") -> AuxCDPTab:
        """
        Open a temporary tab in the profile's default persistent context (so Chrome Gmail
        session cookies remain accessible even when the main QA tab uses `--fresh-context`).
        Focuses this task's own window first when in default context so auxiliary tabs stay
        isolated from other projects' windows.
        """
        if self._chrome_session is None:
            raise RuntimeError("Chrome session is not active")
        browser_ws = self._chrome_session.ws_url
        if self._target_id and not self.fresh_context:
            try:
                cp.cdp_call(browser_ws, "Target.activateTarget", {"targetId": self._target_id})
            except Exception:
                pass
        created = cp.cdp_call(browser_ws, "Target.createTarget", {"url": url})
        tid = str((created or {}).get("targetId") or "")
        if not tid:
            raise RuntimeError(f"Failed to create auxiliary tab for {url}")
        try:
            page_ws = self._find_page_ws_url(self._chrome_session.debug_port, tid)
        except BaseException:
            cp.cdp_call(browser_ws, "Target.closeTarget", {"targetId": tid})
            raise
        return AuxCDPTab(browser_ws=browser_ws, target_id=tid, page_ws=page_ws, close_on_exit=True)

    def attach_existing_target(self, target_id: str) -> AuxCDPTab:
        """Attach to an already-open popup tab (e.g., Google OAuth popup) without closing it on exit."""
        if self._chrome_session is None:
            raise RuntimeError("Chrome session is not active")
        page_ws = self._find_page_ws_url(self._chrome_session.debug_port, target_id, timeout=6.0)
        return AuxCDPTab(
            browser_ws=self._chrome_session.ws_url,
            target_id=target_id,
            page_ws=page_ws,
            close_on_exit=False,
        )

    def bring_to_front(self) -> None:
        if self._chrome_session and self._target_id:
            try:
                cp.cdp_call(self._chrome_session.ws_url, "Target.activateTarget", {"targetId": self._target_id})
            except Exception:
                pass
