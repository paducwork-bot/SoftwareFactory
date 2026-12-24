#!/usr/bin/env python3
"""
SoftwareFactory — Embedded Workspace Browser Preview Engine
===========================================================
Zero-external-pip-dependency backend powering the Antigravity/Codex-style
embedded visual preview + Select & Comment inspector inside `/workspace`.

Provides two seamless preview engines:
  1. Fast Preview Proxy (127.0.0.1:<port> only, SSRF-hardened):
     - Proxies local dev servers same-origin so HTTPS remote dashboards
       (e.g. https://softwarefactory.mexxai.com/workspace) can embed localhost apps
       without Mixed Content errors.
     - Strips frame-blocking headers (`X-Frame-Options`, CSP `frame-ancestors`).
     - Injects the lightweight same-origin Visual Inspector Bridge into HTML responses.
  2. Real Chrome CDP Controller (on-demand, max 1 session, WD_BLACK-only temp dir):
     - Pure Python stdlib RFC 6455 WebSocket client + Chrome DevTools Protocol.
     - Works with external URLs, iframe-blocked sites, Next.js/SPA native paths,
       and Chrome Extensions (`Extensions.loadUnpacked` via `--enable-unsafe-extension-debugging`).
     - Supports live viewport frames, mouse/wheel/keyboard forwarding, DOM hit-testing
       for Select & Comment, and PIL cropped element screenshots.
"""

from __future__ import annotations

import atexit
import base64
import gzip
import hashlib
import hmac
import html
import http.client
import io
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import threading
import time
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

try:
    import chrome_profiles
except ImportError:
    from scripts import chrome_profiles

try:
    import ssrf_policy  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    from . import ssrf_policy  # type: ignore[no-redef]


# ── Isolated Preview Origin & HMAC Ticket Policy (P1.2) ────────────────────────

PREVIEW_COOKIE_NAME = "sf_preview_ticket"
PREVIEW_TICKET_TTL_SECONDS = 3600
INSPECTOR_ASSET_VERSION = "2"
INSPECTOR_JS_PATH = "/__sf_preview_inspector.js"
INSPECTOR_CSS_PATH = "/__sf_preview_inspector.css"
MAX_REGION_ELEMENTS = 12
_PREVIEW_SIGNING_KEY_LOCK = threading.Lock()
_PREVIEW_EPHEMERAL_KEY = secrets.token_hex(32)
_AUTHORIZED_PREVIEW_PORTS_LOCK = threading.Lock()
_AUTHORIZED_PREVIEW_PORTS: dict[int, float] = {}
_BRIDGE_STATUS_LOCK = threading.Lock()
_BRIDGE_STATUS_BY_PORT: dict[int, dict[str, Any]] = {}
BRIDGE_STATUS_TTL_SECONDS = 120.0


def record_preview_bridge_status(
    port: int,
    *,
    status: str,
    reason: str = "",
    content_type: str = "",
    http_status: int = 200,
    path: str = "",
) -> None:
    """Record the latest inspector-injection diagnostic for a proxied local port."""
    try:
        p = int(port)
    except (TypeError, ValueError):
        return
    with _BRIDGE_STATUS_LOCK:
        _BRIDGE_STATUS_BY_PORT[p] = {
            "port": p,
            "status": str(status or "unknown"),
            "reason": str(reason or "")[:300],
            "content_type": str(content_type or "")[:120],
            "http_status": int(http_status or 0),
            "path": str(path or "")[:200],
            "updated_at": time.time(),
        }
        if len(_BRIDGE_STATUS_BY_PORT) > 64:
            oldest = min(_BRIDGE_STATUS_BY_PORT.items(), key=lambda kv: kv[1].get("updated_at", 0.0))[0]
            _BRIDGE_STATUS_BY_PORT.pop(oldest, None)


def get_preview_bridge_status(port: int) -> dict[str, Any]:
    """Return the latest inspector-injection diagnostic for a proxied local port."""
    try:
        p = int(port)
    except (TypeError, ValueError):
        return {"port": 0, "status": "unknown", "reason": "invalid_port"}
    with _BRIDGE_STATUS_LOCK:
        entry = _BRIDGE_STATUS_BY_PORT.get(p)
        if entry:
            if (time.time() - float(entry.get("updated_at") or 0.0)) <= BRIDGE_STATUS_TTL_SECONDS:
                return dict(entry)
            _BRIDGE_STATUS_BY_PORT.pop(p, None)
    return {"port": p, "status": "unknown", "reason": ""}


def _get_preview_signing_key(dashboard_secret: str = "") -> bytes:
    """Derive an isolated HMAC key for preview tickets (distinct from Dashboard session signing)."""
    seed = (dashboard_secret or "").strip() or os.environ.get("SF_PREVIEW_SIGNING_SECRET", "").strip()
    if seed:
        return hashlib.sha256(f"sf-preview-ticket-v1:{seed}".encode("utf-8")).digest()
    with _PREVIEW_SIGNING_KEY_LOCK:
        return hashlib.sha256(f"sf-preview-ticket-ephemeral:{_PREVIEW_EPHEMERAL_KEY}".encode("utf-8")).digest()


def _normalize_origin(raw_origin: str) -> str:
    s = str(raw_origin or "").strip()
    if not s:
        return ""
    try:
        u = urlparse(s)
        if u.scheme in ("http", "https") and u.netloc and not u.username and not u.password:
            return f"{u.scheme.lower()}://{u.netloc.lower()}"
    except Exception:
        pass
    return ""


def authorize_preview_port(port: int, *, ttl_seconds: int = PREVIEW_TICKET_TTL_SECONDS) -> int:
    """Validate and register a loopback dev-server port into the short-lived preview allowlist."""
    valid_port = validate_local_port(port)
    exp = time.time() + max(60, int(ttl_seconds))
    with _AUTHORIZED_PREVIEW_PORTS_LOCK:
        now = time.time()
        for p in [k for k, v in _AUTHORIZED_PREVIEW_PORTS.items() if v <= now]:
            _AUTHORIZED_PREVIEW_PORTS.pop(p, None)
        _AUTHORIZED_PREVIEW_PORTS[valid_port] = exp
    return valid_port


def is_preview_port_authorized(port: int) -> bool:
    try:
        p = int(port)
    except (TypeError, ValueError):
        return False
    now = time.time()
    with _AUTHORIZED_PREVIEW_PORTS_LOCK:
        exp = _AUTHORIZED_PREVIEW_PORTS.get(p, 0.0)
        if exp <= now:
            _AUTHORIZED_PREVIEW_PORTS.pop(p, None)
            return False
        return True


def issue_preview_ticket(
    port: int,
    *,
    dashboard_origin: str,
    session_key: str = "",
    signing_secret: str = "",
    ttl_seconds: int = PREVIEW_TICKET_TTL_SECONDS,
) -> tuple[str, dict[str, Any]]:
    """Mint an HMAC-SHA256 preview ticket bound to `(port, dashboard_origin, session_key, exp)`."""
    valid_port = authorize_preview_port(port, ttl_seconds=ttl_seconds)
    clean_origin = _normalize_origin(dashboard_origin)
    if not clean_origin:
        raise ValueError("Valid dashboard_origin is required to issue a preview ticket")
    exp = int(time.time()) + max(60, min(86400, int(ttl_seconds)))
    sess_hash = hashlib.sha256((session_key or "local").encode("utf-8")).hexdigest()[:16]
    payload = {
        "p": valid_port,
        "o": clean_origin,
        "s": sess_hash,
        "e": exp,
        "n": secrets.token_hex(6),
    }
    raw_b64 = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).decode("ascii").rstrip("=")
    sig = hmac.new(_get_preview_signing_key(signing_secret), raw_b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{raw_b64}.{sig}", {"port": valid_port, "dashboard_origin": clean_origin, "exp": exp}


def verify_preview_ticket(
    ticket: str | None,
    *,
    expected_port: int,
    signing_secret: str = "",
) -> dict[str, Any] | None:
    """Verify HMAC signature, expiration, port match, and active port allowlist. Returns payload dict or None."""
    tok = str(ticket or "").strip()
    if not tok or "." not in tok:
        return None
    parts = tok.split(".", 1)
    if len(parts) != 2:
        return None
    raw_b64, sig = parts[0].strip(), parts[1].strip()
    if not raw_b64 or not sig or len(sig) != 64:
        return None
    expected_sig = hmac.new(_get_preview_signing_key(signing_secret), raw_b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return None
    pad = "=" * ((4 - len(raw_b64) % 4) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(raw_b64 + pad).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    try:
        t_port = int(data.get("p") or 0)
        t_exp = int(data.get("e") or 0)
    except (TypeError, ValueError):
        return None
    if t_port != int(expected_port):
        return None
    if t_exp <= int(time.time()):
        return None
    try:
        validate_local_port(t_port)
    except ValueError:
        return None
    if not is_preview_port_authorized(t_port):
        return None
    origin = _normalize_origin(str(data.get("o") or ""))
    if not origin:
        return None
    return {"port": t_port, "dashboard_origin": origin, "exp": t_exp, "session_hash": str(data.get("s") or "")}


def parse_preview_host_port(host_header: str, *, public_preview_domain: str = "") -> tuple[int, str] | None:
    """Parse isolated preview hostname (`preview-<port>.localhost[:3457]` or `p-<port>.<domain>`)."""
    raw = str(host_header or "").strip().lower()
    if not raw:
        return None
    host_only = raw.split(":", 1)[0].strip()
    m_local = re.fullmatch(r"preview-(\d{4,5})\.localhost", host_only)
    if m_local:
        return int(m_local.group(1)), raw
    pub = str(public_preview_domain or os.environ.get("SF_PREVIEW_PUBLIC_DOMAIN") or "").strip().lower().lstrip(".")
    if pub:
        m_pub = re.fullmatch(rf"p-(\d{{4,5}})\.{re.escape(pub)}", host_only)
        if m_pub:
            return int(m_pub.group(1)), raw
    return None


def resolve_preview_access_contract(
    *,
    dashboard_origin: str,
    port: int,
    target_path: str = "/",
    preview_port: int = 3457,
    public_preview_domain: str = "",
) -> dict[str, Any]:
    """Determine isolated preview mode (`isolated_iframe` vs `cdp_stream`) per P1.2 contract.

    - Local loopback Dashboard -> `http://preview-<port>.localhost:<preview_port>`
    - HTTPS Dashboard with configured `SF_PREVIEW_PUBLIC_DOMAIN` (e.g. `preview.mexxai.com`) -> `https://p-<port>.<domain>`
    - Tailscale IP or HTTPS without dedicated preview domain -> `cdp_stream` (avoids shared origin / Mixed Content).
    """
    valid_port = validate_local_port(port)
    clean_origin = _normalize_origin(dashboard_origin)
    u = urlparse(clean_origin) if clean_origin else None
    host = (u.hostname or "").lower() if u else ""
    scheme = (u.scheme or "http").lower() if u else "http"
    clean_path = target_path if str(target_path or "").startswith("/") else ("/" + str(target_path or ""))

    if scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        p_origin = f"http://preview-{valid_port}.localhost:{int(preview_port)}"
        return {
            "mode": "isolated_iframe",
            "preview_origin": p_origin,
            "preview_base_url": f"{p_origin}{clean_path}",
            "dashboard_origin": clean_origin,
        }

    pub = str(public_preview_domain or os.environ.get("SF_PREVIEW_PUBLIC_DOMAIN") or "").strip().lower().lstrip(".")
    if pub and scheme == "https":
        p_origin = f"https://p-{valid_port}.{pub}"
        return {
            "mode": "isolated_iframe",
            "preview_origin": p_origin,
            "preview_base_url": f"{p_origin}{clean_path}",
            "dashboard_origin": clean_origin,
        }

    return {
        "mode": "cdp_stream",
        "preview_origin": "",
        "preview_base_url": "",
        "dashboard_origin": clean_origin,
        "fallback_reason": (
            "Remote/HTTPS Dashboard without dedicated preview domain uses isolated CDP Stream "
            "to prevent Mixed Content and cross-preview origin sharing."
        ),
    }

try:
    from PIL import Image  # type: ignore
    HAS_PIL = True
except Exception:
    HAS_PIL = False

WD_BLACK_ROOT = Path("/Volumes/WD_BLACK")
WD_BLACK_SYSTEM = Path("/Volumes/WD_BLACK/System")
WD_BLACK_TEMP = Path("/Volumes/WD_BLACK/System/Temp")
WD_BLACK_PROFILES = Path("/Volumes/WD_BLACK/System/Chrome_Profiles")

DEFAULT_DEV_PORTS = (
    3000, 3001, 3002, 3003,
    4000, 4173, 4200, 4321,
    5000, 5173, 5174, 5175, 5500,
    8000, 8080, 8081, 8787, 8788, 8888,
    19006,
)

CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)

HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
})

STRIP_FRAME_HEADERS = frozenset({
    "x-frame-options",
    "content-security-policy-report-only",
})

EXTENSION_SKIP_DIRS = frozenset({
    ".git", "node_modules", ".next", ".venv", "venv", "__pycache__",
    ".turbo", ".cache", ".wrangler", "coverage", "vendor", "Backups",
    "admin-data", "credentials", ".svn", ".hg",
})

BUILT_DIR_HINTS = ("build", "dist", "out", ".output", "chrome-mv3", "release")

# ── Shared Element & Region Extraction JS (used by Isolated Bridge & CDP Mode) ─

ELEMENT_EXTRACT_JS_FN = r"""
function __sfCssEscape(str) {
  if (window.CSS && typeof window.CSS.escape === 'function') return window.CSS.escape(str);
  return String(str).replace(/([^\w-])/g, '\\$1');
}

function __sfBuildUniqueSelector(node, rootDoc) {
  if (!node || node.nodeType !== 1) return '';
  var root = rootDoc || (node.getRootNode && node.getRootNode()) || document;
  if (typeof root.querySelectorAll !== 'function') root = document;
  var tag = (node.tagName || '').toLowerCase();
  if (node.id && /^[A-Za-z_][\w-]*$/.test(node.id)) {
    var idSel = '#' + __sfCssEscape(node.id);
    try { if (root.querySelectorAll(idSel).length === 1) return idSel; } catch (_) {}
  }
  var tid = node.getAttribute && (node.getAttribute('data-testid') || node.getAttribute('data-test-id') || node.getAttribute('data-cy'));
  if (tid && tid.length <= 80) {
    var tidSel = '[data-testid="' + tid.replace(/\\/g, '\\\\').replace(/"/g, '\\"') + '"]';
    try { if (root.querySelectorAll(tidSel).length === 1) return tidSel; } catch (_) {}
  }
  var parts = [];
  var cur = node;
  var depth = 0;
  while (cur && cur.nodeType === 1 && depth < 6) {
    var t = (cur.tagName || '').toLowerCase();
    if (!t || t === 'html') break;
    if (cur.id && /^[A-Za-z_][\w-]*$/.test(cur.id)) {
      parts.unshift('#' + __sfCssEscape(cur.id));
      break;
    }
    var part = t;
    var clsList = (typeof cur.className === 'string' ? cur.className : '')
      .split(/\s+/)
      .filter(function(c) { return c && c.length <= 36 && c.indexOf('sf-') !== 0 && !/[:/\[\]]/.test(c); })
      .slice(0, 2);
    if (clsList.length) {
      part += '.' + clsList.map(__sfCssEscape).join('.');
    }
    var parent = cur.parentElement;
    if (parent) {
      var siblings = Array.prototype.filter.call(parent.children, function(ch) {
        return ch.tagName === cur.tagName;
      });
      if (siblings.length > 1) {
        var idx = siblings.indexOf(cur) + 1;
        part += ':nth-of-type(' + idx + ')';
      }
    }
    parts.unshift(part);
    var candidate = parts.join(' > ');
    try {
      if (root.querySelectorAll(candidate).length === 1) return candidate;
    } catch (_) {}
    cur = parent;
    depth += 1;
  }
  return parts.join(' > ') || tag;
}

function __sfGetShadowHostChain(node) {
  var hosts = [];
  var cur = node;
  var guard = 0;
  while (cur && guard < 6) {
    var root = cur.getRootNode && cur.getRootNode();
    if (root && root !== document && root.host && root.host.nodeType === 1) {
      var hostEl = root.host;
      var hostRoot = (hostEl.getRootNode && hostEl.getRootNode()) || document;
      hosts.unshift(__sfBuildUniqueSelector(hostEl, hostRoot));
      cur = hostEl;
      guard += 1;
    } else {
      break;
    }
  }
  return hosts;
}

function __sfDeepElementFromPoint(px, py) {
  var el = document.elementFromPoint(px, py);
  var guard = 0;
  while (el && el.shadowRoot && typeof el.shadowRoot.elementFromPoint === 'function' && guard < 6) {
    var inner = el.shadowRoot.elementFromPoint(px, py);
    if (!inner || inner === el) break;
    el = inner;
    guard += 1;
  }
  return el;
}

function __sfResolveSelector(selector, shadowHostSelectors) {
  if (!selector || typeof selector !== 'string') return null;
  var root = document;
  if (Array.isArray(shadowHostSelectors) && shadowHostSelectors.length) {
    for (var i = 0; i < shadowHostSelectors.length && i < 6; i++) {
      var hs = shadowHostSelectors[i];
      if (!hs || typeof hs !== 'string') return null;
      var host = null;
      try { host = root.querySelector(hs); } catch (_) { return null; }
      if (!host || !host.shadowRoot) return null;
      root = host.shadowRoot;
    }
  }
  try {
    return root.querySelector(selector);
  } catch (_) {
    return null;
  }
}

function __sfExtractElementInfo(el) {
  if (!el || el.nodeType !== 1) return null;
  if (el.closest && el.closest('[data-sf-ui="1"]')) return null;

  var tag = (el.tagName || '').toLowerCase();
  var id = typeof el.id === 'string' ? el.id.trim() : '';
  var rawCls = typeof el.className === 'string'
    ? el.className
    : (el.className && typeof el.className.baseVal === 'string' ? el.className.baseVal : '');
  var classes = rawCls.split(/\s+/).filter(Boolean).filter(function(c) { return c.length <= 64; }).slice(0, 8);
  var root = (el.getRootNode && el.getRootNode()) || document;
  var shadowHosts = __sfGetShadowHostChain(el);

  function buildDomPath(node) {
    var segs = [];
    var cur = node;
    var guard = 0;
    while (cur && cur.nodeType === 1 && guard < 5) {
      var t = (cur.tagName || '').toLowerCase();
      if (t === 'html' || t === 'body') break;
      var s = t;
      if (cur.id) s += '#' + cur.id;
      else {
        var c0 = (typeof cur.className === 'string' ? cur.className : '').trim().split(/\s+/).filter(Boolean)[0];
        if (c0 && c0.length <= 32) s += '.' + c0;
      }
      segs.unshift(s);
      cur = cur.parentElement;
      guard += 1;
    }
    return segs.join(' > ') || tag;
  }

  function buildAncestors(node) {
    var list = [];
    var cur = node;
    var guard = 0;
    while (cur && guard < 5) {
      var next = cur.parentElement;
      if (!next) {
        var rn = cur.getRootNode && cur.getRootNode();
        if (rn && rn !== document && rn.host && rn.host.nodeType === 1) {
          next = rn.host;
        }
      }
      if (!next || next.nodeType !== 1) break;
      var nt = (next.tagName || '').toLowerCase();
      if (!nt || nt === 'html') break;
      var nr = next.getBoundingClientRect();
      var nc0 = (typeof next.className === 'string' ? next.className : '').trim().split(/\s+/).filter(Boolean)[0] || '';
      var nRoot = (next.getRootNode && next.getRootNode()) || document;
      list.push({
        tag: nt,
        id: typeof next.id === 'string' ? next.id.trim() : '',
        cls: nc0.length <= 32 ? nc0 : '',
        selector: __sfBuildUniqueSelector(next, nRoot),
        shadowHostSelectors: __sfGetShadowHostChain(next),
        rect: {
          x: Math.round(nr.left),
          y: Math.round(nr.top),
          width: Math.round(nr.width),
          height: Math.round(nr.height)
        }
      });
      if (nt === 'body') break;
      cur = next;
      guard += 1;
    }
    return list;
  }

  function detectFrameworkComponent(node) {
    try {
      var keys = Object.keys(node);
      var fiberKey = keys.find(function(k) {
        return k.indexOf('__reactFiber$') === 0 || k.indexOf('__reactInternalInstance$') === 0;
      });
      if (fiberKey) {
        var fiber = node[fiberKey];
        var hops = 0;
        var compName = '';
        var fileName = '';
        var lineNumber = 0;
        while (fiber && hops < 24) {
          if (!fileName && fiber._debugSource && fiber._debugSource.fileName) {
            fileName = String(fiber._debugSource.fileName);
            lineNumber = Number(fiber._debugSource.lineNumber || 0);
          }
          var fType = fiber.type;
          if (!compName && fType && (typeof fType === 'function' || typeof fType === 'object')) {
            var nm = fType.displayName || fType.name || (fType.render && (fType.render.displayName || fType.render.name)) || '';
            if (nm && !/^(Fragment|Suspense|Provider|Consumer|Context|ForwardRef|Memo)$/i.test(nm)) {
              compName = String(nm);
            }
          }
          if (compName && fileName) break;
          fiber = fiber._debugOwner || fiber.return;
          hops += 1;
        }
        if (compName || fileName) {
          return { framework: 'react', name: compName, fileName: fileName, lineNumber: lineNumber };
        }
      }
      if (node.__vueParentComponent) {
        var vc = node.__vueParentComponent;
        var vt = vc.type || {};
        var vn = vt.__name || vt.name || '';
        var vf = vt.__file || '';
        if (vn || vf) return { framework: 'vue', name: String(vn), fileName: String(vf), lineNumber: 0 };
      }
    } catch (_) {}
    return null;
  }

  var crossOriginFrame = false;
  if (tag === 'iframe') {
    try { void el.contentDocument; } catch (_) { crossOriginFrame = true; }
  }

  var r = el.getBoundingClientRect();
  var cs = window.getComputedStyle(el);
  var rawText = (el.innerText || el.textContent || el.value || el.getAttribute('placeholder') || el.getAttribute('alt') || '').replace(/\s+/g, ' ').trim();
  var outerSnippet = '';
  try {
    var clone = el.cloneNode(false);
    outerSnippet = String(clone.outerHTML || '').slice(0, 320);
  } catch (_) {}

  return {
    type: 'element',
    tag: tag,
    id: id,
    classes: classes,
    selector: __sfBuildUniqueSelector(el, root),
    shadowHostSelectors: shadowHosts,
    inShadowDom: shadowHosts.length > 0,
    crossOriginFrame: crossOriginFrame,
    domPath: buildDomPath(el),
    ancestors: buildAncestors(el),
    text: rawText.slice(0, 180),
    ariaLabel: (el.getAttribute('aria-label') || '').slice(0, 120),
    role: (el.getAttribute('role') || '').slice(0, 48),
    testId: (el.getAttribute('data-testid') || el.getAttribute('data-test-id') || '').slice(0, 80),
    href: tag === 'a' ? String(el.getAttribute('href') || '').slice(0, 200) : '',
    src: (tag === 'img' || tag === 'video' || tag === 'iframe') ? String(el.getAttribute('src') || '').slice(0, 200) : '',
    rect: {
      x: Math.round(r.left),
      y: Math.round(r.top),
      width: Math.round(r.width),
      height: Math.round(r.height)
    },
    pageRect: {
      x: Math.round(r.left + (window.scrollX || 0)),
      y: Math.round(r.top + (window.scrollY || 0)),
      width: Math.round(r.width),
      height: Math.round(r.height)
    },
    scroll: { x: Math.round(window.scrollX || 0), y: Math.round(window.scrollY || 0) },
    viewport: { width: window.innerWidth || 0, height: window.innerHeight || 0 },
    styles: {
      display: cs.display,
      position: cs.position,
      color: cs.color,
      backgroundColor: cs.backgroundColor,
      fontSize: cs.fontSize,
      fontWeight: cs.fontWeight,
      fontFamily: String(cs.fontFamily || '').split(',')[0].replace(/['"]/g, '').trim(),
      padding: cs.padding,
      margin: cs.margin,
      gap: cs.gap,
      borderRadius: cs.borderRadius
    },
    component: detectFrameworkComponent(el),
    outerHTML: outerSnippet,
    url: window.location.href,
    pageTitle: document.title || ''
  };
}

function __sfExtractRegionInfo(rx, ry, rw, rh, maxEls) {
  var vw = window.innerWidth || 0;
  var vh = window.innerHeight || 0;
  var x1 = Math.max(0, Math.min(vw, Math.round(Number(rx) || 0)));
  var y1 = Math.max(0, Math.min(vh, Math.round(Number(ry) || 0)));
  var x2 = Math.max(x1, Math.min(vw, Math.round((Number(rx) || 0) + (Number(rw) || 0))));
  var y2 = Math.max(y1, Math.min(vh, Math.round((Number(ry) || 0) + (Number(rh) || 0))));
  var width = Math.max(1, x2 - x1);
  var height = Math.max(1, y2 - y1);
  var cap = Math.max(1, Math.min(20, Number(maxEls) || 12));

  var semanticTags = {
    a: 1, button: 1, input: 1, select: 1, textarea: 1, label: 1,
    h1: 1, h2: 1, h3: 1, h4: 1, h5: 1, h6: 1,
    img: 1, svg: 1, video: 1, canvas: 1,
    p: 1, li: 1, td: 1, th: 1, code: 1, pre: 1, summary: 1
  };
  var all = [];
  var maxScan = 2500;
  var scanTruncated = false;
  function collectElements(root, depth) {
    if (!root || depth > 5 || scanTruncated) return;
    var list = root.querySelectorAll ? root.querySelectorAll('*') : [];
    for (var k = 0; k < list.length; k++) {
      if (all.length >= maxScan) {
        scanTruncated = true;
        return;
      }
      var el = list[k];
      all.push(el);
      if (el && el.shadowRoot) {
        collectElements(el.shadowRoot, depth + 1);
      }
    }
  }
  if (document.body) collectElements(document.body, 0);
  var scanned = all.length;
  var matched = [];
  var includedNodes = [];

  for (var i = 0; i < scanned; i++) {
    var node = all[i];
    if (!node || node.nodeType !== 1) continue;
    if (node.closest && node.closest('[data-sf-ui="1"]')) continue;
    var tag = (node.tagName || '').toLowerCase();
    if (tag === 'script' || tag === 'style' || tag === 'link' || tag === 'meta' || tag === 'noscript') continue;
    var r = node.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    var ix1 = Math.max(x1, r.left);
    var iy1 = Math.max(y1, r.top);
    var ix2 = Math.min(x2, r.right);
    var iy2 = Math.min(y2, r.bottom);
    if (ix2 <= ix1 || iy2 <= iy1) continue;
    var isGiantWrapper = (r.width > width * 1.8 && r.height > height * 1.8 && node.children && node.children.length > 0);
    if (isGiantWrapper) continue;
    var cs = window.getComputedStyle(node);
    if (cs.visibility === 'hidden' || cs.display === 'none' || Number(cs.opacity) === 0) continue;
    var hasRole = Boolean(node.getAttribute && node.getAttribute('role'));
    var isLeaf = !node.children || node.children.length === 0;
    if (!semanticTags[tag] && !hasRole && !isLeaf) continue;

    var dupInsideInteractive = false;
    for (var j = 0; j < includedNodes.length; j++) {
      var prev = includedNodes[j];
      var pt = (prev.tagName || '').toLowerCase();
      if ((pt === 'button' || pt === 'a' || pt === 'label') && prev.contains(node)) {
        dupInsideInteractive = true;
        break;
      }
    }
    if (dupInsideInteractive) continue;

    includedNodes.push(node);
    var rawCls = typeof node.className === 'string' ? node.className : '';
    var classes = rawCls.split(/\s+/).filter(Boolean).filter(function(c) { return c.length <= 64; }).slice(0, 4);
    var txt = (node.innerText || node.textContent || node.value || node.getAttribute('placeholder') || node.getAttribute('alt') || '').replace(/\s+/g, ' ').trim();
    var nodeRoot = (node.getRootNode && node.getRootNode()) || document;
    var nodeShadowHosts = __sfGetShadowHostChain(node);
    matched.push({
      tag: tag,
      id: typeof node.id === 'string' ? node.id.trim() : '',
      classes: classes,
      selector: __sfBuildUniqueSelector(node, nodeRoot),
      shadowHostSelectors: nodeShadowHosts,
      text: txt.slice(0, 100),
      rect: {
        x: Math.round(r.left),
        y: Math.round(r.top),
        width: Math.round(r.width),
        height: Math.round(r.height)
      }
    });
  }

  var total = matched.length;
  var sx = Math.round(window.scrollX || 0);
  var sy = Math.round(window.scrollY || 0);
  return {
    type: 'region',
    rect: { x: x1, y: y1, width: width, height: height },
    pageRect: { x: x1 + sx, y: y1 + sy, width: width, height: height },
    scroll: { x: sx, y: sy },
    viewport: { width: vw, height: vh },
    elements: matched.slice(0, cap),
    elementsTotal: total,
    elementsTruncated: total > cap || scanTruncated,
    scanned: scanned,
    scanTruncated: scanTruncated,
    url: window.location.href,
    pageTitle: document.title || ''
  };
}
"""

INSPECTOR_BRIDGE_CSS = """/* SoftwareFactory Preview Visual Inspector (External CSP-Safe Stylesheet) */
.sf-insp-root {
  position: fixed;
  inset: 0;
  pointer-events: none;
  z-index: 2147483646;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
}
.sf-insp-box {
  position: fixed;
  display: none;
  border: 2px solid #2563eb;
  background: rgba(37, 99, 235, 0.10);
  border-radius: 4px;
  box-sizing: border-box;
  pointer-events: none;
  transition: left 35ms ease-out, top 35ms ease-out, width 35ms ease-out, height 35ms ease-out;
  box-shadow: 0 0 0 1px rgba(255, 255, 255, 0.72) inset, 0 2px 10px rgba(37, 99, 235, 0.16);
}
.sf-insp-box.is-locked {
  border-color: #f97316;
  background: rgba(249, 115, 22, 0.12);
  box-shadow: 0 0 0 1px rgba(255, 255, 255, 0.78) inset, 0 0 0 3px rgba(249, 115, 22, 0.22);
}
.sf-insp-badge {
  position: fixed;
  display: none;
  background: #111827;
  color: #f9fafb;
  font-size: 11px;
  font-weight: 600;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  line-height: 1.3;
  padding: 3px 8px;
  border-radius: 6px;
  border: 1px solid rgba(255, 255, 255, 0.14);
  white-space: nowrap;
  max-width: 360px;
  overflow: hidden;
  text-overflow: ellipsis;
  box-shadow: 0 6px 18px rgba(0, 0, 0, 0.30);
  pointer-events: none;
}
.sf-insp-badge.is-locked {
  background: #ea580c;
  border-color: rgba(255, 255, 255, 0.24);
}
.sf-insp-marquee {
  position: fixed;
  display: none;
  border: 2px dashed #2563eb;
  background: rgba(37, 99, 235, 0.12);
  border-radius: 6px;
  box-sizing: border-box;
  pointer-events: none;
  box-shadow: 0 0 0 1px rgba(255, 255, 255, 0.55) inset;
}
.sf-insp-marquee-size {
  position: fixed;
  display: none;
  background: #2563eb;
  color: #ffffff;
  font-size: 11px;
  font-weight: 700;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  padding: 2px 7px;
  border-radius: 999px;
  box-shadow: 0 4px 12px rgba(37, 99, 235, 0.35);
  pointer-events: none;
  white-space: nowrap;
}
.sf-insp-region-box {
  position: fixed;
  border: 2px dashed rgba(37, 99, 235, 0.78);
  background: rgba(37, 99, 235, 0.08);
  border-radius: 6px;
  box-sizing: border-box;
  pointer-events: none;
  transition: border-color 120ms ease, background 120ms ease;
}
.sf-insp-region-box.active {
  border-color: #f97316;
  background: rgba(249, 115, 22, 0.12);
}
.sf-insp-pin {
  position: fixed;
  width: 24px;
  height: 24px;
  border-radius: 999px;
  background: #2563eb;
  color: #ffffff;
  font-size: 11px;
  font-weight: 700;
  display: flex;
  align-items: center;
  justify-content: center;
  border: 2px solid #ffffff;
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.34);
  cursor: pointer;
  pointer-events: auto;
  transform: translate(-50%, -50%);
  transition: transform 120ms ease, background 120ms ease, box-shadow 120ms ease;
}
.sf-insp-pin:hover,
.sf-insp-pin.active {
  transform: translate(-50%, -50%) scale(1.16);
  background: #f97316;
  box-shadow: 0 6px 16px rgba(249, 115, 22, 0.42);
}
.sf-insp-pin.is-stale {
  opacity: 0.72;
  border-style: dashed;
}
html.sf-select-active,
html.sf-select-active * {
  cursor: crosshair !important;
  user-select: none !important;
  -webkit-user-select: none !important;
}
"""


def build_inspector_bridge_js() -> str:
    """Return the standalone CSP-safe external JS for /__sf_preview_inspector.js (no runtime <style>, challenge-bound protocol v2)."""
    return (
        "(function(){\n"
        "  if (window.__SF_INSPECTOR_INSTALLED__) return;\n"
        "  window.__SF_INSPECTOR_INSTALLED__ = true;\n"
        "\n"
        "  var scriptEl = document.currentScript || document.querySelector('script[data-sf-inspector=\"1\"]');\n"
        "  var ds = (scriptEl && scriptEl.dataset) || {};\n"
        "  var CFG = {\n"
        "    port: Number(ds.sfPort || 0),\n"
        "    origin: String(ds.sfOrigin || ''),\n"
        "    dashboardOrigin: String(ds.sfDashboardOrigin || ''),\n"
        "    bridgeVer: Number(ds.sfBridgeVer || 2)\n"
        "  };\n"
        f"{ELEMENT_EXTRACT_JS_FN}\n"
        "  var selectMode = false;\n"
        "  var selectionLocked = false;\n"
        "  var pins = [];\n"
        "  var activePinId = '';\n"
        "  var lastHovered = null;\n"
        "  var activeGen = 0;\n"
        "  var activeChallenge = '';\n"
        "  var overlay = null;\n"
        "  var hoverBox = null;\n"
        "  var hoverBadge = null;\n"
        "  var marqueeBox = null;\n"
        "  var marqueeSize = null;\n"
        "  var pinLayer = null;\n"
        "\n"
        "  // Pointer selection state machine (idle -> pressing -> dragging -> idle)\n"
        "  var ptrState = { phase: 'idle', pointerId: null, startX: 0, startY: 0, curX: 0, curY: 0 };\n"
        "  var suppressClickUntil = 0;\n"
        "  var DRAG_THRESHOLD_PX = 8;\n"
        "\n"
        "  function postRaw(type, payload) {\n"
        "    if (!CFG.dashboardOrigin || !window.parent || window.parent === window) return;\n"
        "    try {\n"
        "      window.parent.postMessage({\n"
        "        source: 'sf-preview-inspector',\n"
        "        bridgeVer: CFG.bridgeVer,\n"
        "        gen: activeGen,\n"
        "        challenge: activeChallenge,\n"
        "        type: type,\n"
        "        payload: payload || {}\n"
        "      }, CFG.dashboardOrigin);\n"
        "    } catch (_) {}\n"
        "  }\n"
        "\n"
        "  function post(type, payload) {\n"
        "    if (!activeChallenge || !activeGen) return;\n"
        "    postRaw(type, payload);\n"
        "  }\n"
        "\n"
        "  function cleanUrlForDisplay(href) {\n"
        "    try {\n"
        "      var u = new URL(href, window.location.href);\n"
        "      var prefix = CFG.port ? ('/api/preview-proxy/' + CFG.port) : '';\n"
        "      if (prefix && (u.pathname === prefix || u.pathname.indexOf(prefix + '/') === 0)) {\n"
        "        var rest = u.pathname.slice(prefix.length) || '/';\n"
        "        return CFG.origin + rest + u.search + u.hash;\n"
        "      }\n"
        "      return (CFG.origin || u.origin) + u.pathname + u.search + u.hash;\n"
        "    } catch (_) {\n"
        "      return CFG.origin ? (CFG.origin + '/') : window.location.href;\n"
        "    }\n"
        "  }\n"
        "\n"
        "  function currentViewport() {\n"
        "    return { width: window.innerWidth || 0, height: window.innerHeight || 0 };\n"
        "  }\n"
        "\n"
        "  function ensureOverlay() {\n"
        "    if (overlay && overlay.isConnected) return;\n"
        "    overlay = document.createElement('div');\n"
        "    overlay.className = 'sf-insp-root';\n"
        "    overlay.setAttribute('data-sf-ui', '1');\n"
        "\n"
        "    hoverBox = document.createElement('div');\n"
        "    hoverBox.className = 'sf-insp-box';\n"
        "    hoverBox.setAttribute('data-sf-ui', '1');\n"
        "\n"
        "    hoverBadge = document.createElement('div');\n"
        "    hoverBadge.className = 'sf-insp-badge';\n"
        "    hoverBadge.setAttribute('data-sf-ui', '1');\n"
        "\n"
        "    marqueeBox = document.createElement('div');\n"
        "    marqueeBox.className = 'sf-insp-marquee';\n"
        "    marqueeBox.setAttribute('data-sf-ui', '1');\n"
        "\n"
        "    marqueeSize = document.createElement('div');\n"
        "    marqueeSize.className = 'sf-insp-marquee-size';\n"
        "    marqueeSize.setAttribute('data-sf-ui', '1');\n"
        "\n"
        "    pinLayer = document.createElement('div');\n"
        "    pinLayer.setAttribute('data-sf-ui', '1');\n"
        "\n"
        "    overlay.appendChild(pinLayer);\n"
        "    overlay.appendChild(hoverBox);\n"
        "    overlay.appendChild(hoverBadge);\n"
        "    overlay.appendChild(marqueeBox);\n"
        "    overlay.appendChild(marqueeSize);\n"
        "    (document.body || document.documentElement).appendChild(overlay);\n"
        "  }\n"
        "\n"
        "  function hideHover() {\n"
        "    if (hoverBox) {\n"
        "      hoverBox.style.display = 'none';\n"
        "      hoverBox.classList.remove('is-locked');\n"
        "    }\n"
        "    if (hoverBadge) {\n"
        "      hoverBadge.style.display = 'none';\n"
        "      hoverBadge.classList.remove('is-locked');\n"
        "    }\n"
        "  }\n"
        "\n"
        "  function hideMarquee() {\n"
        "    if (marqueeBox) marqueeBox.style.display = 'none';\n"
        "    if (marqueeSize) marqueeSize.style.display = 'none';\n"
        "  }\n"
        "\n"
        "  function showBoxForRect(r, label, locked) {\n"
        "    if (!r || (r.width <= 0 && r.height <= 0)) { hideHover(); return; }\n"
        "    ensureOverlay();\n"
        "    hoverBox.style.display = 'block';\n"
        "    hoverBox.style.left = r.left + 'px';\n"
        "    hoverBox.style.top = r.top + 'px';\n"
        "    hoverBox.style.width = r.width + 'px';\n"
        "    hoverBox.style.height = r.height + 'px';\n"
        "    hoverBox.classList.toggle('is-locked', Boolean(locked));\n"
        "\n"
        "    hoverBadge.textContent = label;\n"
        "    hoverBadge.style.display = 'block';\n"
        "    hoverBadge.classList.toggle('is-locked', Boolean(locked));\n"
        "    var topPos = r.top >= 28 ? (r.top - 26) : Math.min(Math.max(4, window.innerHeight - 26), r.top + r.height + 6);\n"
        "    hoverBadge.style.left = Math.max(4, Math.min(Math.max(4, window.innerWidth - 240), r.left)) + 'px';\n"
        "    hoverBadge.style.top = Math.max(4, topPos) + 'px';\n"
        "  }\n"
        "\n"
        "  function showBoxForEl(el, locked) {\n"
        "    if (!el || el.nodeType !== 1) { hideHover(); return; }\n"
        "    var r = el.getBoundingClientRect();\n"
        "    var tag = (el.tagName || '').toLowerCase();\n"
        "    var lbl = '<' + tag + (el.id ? '#' + el.id : '') + '>';\n"
        "    var cls0 = (typeof el.className === 'string' ? el.className : '').trim().split(/\\s+/).filter(Boolean)[0];\n"
        "    if (!el.id && cls0 && cls0.length <= 28) lbl = '<' + tag + '.' + cls0 + '>';\n"
        "    lbl += '  ' + Math.round(r.width) + '×' + Math.round(r.height);\n"
        "    showBoxForRect({ left: r.left, top: r.top, width: r.width, height: r.height }, lbl, locked);\n"
        "  }\n"
        "\n"
        "  function updateMarqueeVisual(x1, y1, x2, y2) {\n"
        "    ensureOverlay();\n"
        "    var vw = window.innerWidth || 0;\n"
        "    var vh = window.innerHeight || 0;\n"
        "    var left = Math.max(0, Math.min(vw, Math.min(x1, x2)));\n"
        "    var top = Math.max(0, Math.min(vh, Math.min(y1, y2)));\n"
        "    var right = Math.max(0, Math.min(vw, Math.max(x1, x2)));\n"
        "    var bottom = Math.max(0, Math.min(vh, Math.max(y1, y2)));\n"
        "    var w = Math.max(1, right - left);\n"
        "    var h = Math.max(1, bottom - top);\n"
        "    marqueeBox.style.display = 'block';\n"
        "    marqueeBox.style.left = left + 'px';\n"
        "    marqueeBox.style.top = top + 'px';\n"
        "    marqueeBox.style.width = w + 'px';\n"
        "    marqueeBox.style.height = h + 'px';\n"
        "    marqueeSize.textContent = Math.round(w) + ' × ' + Math.round(h);\n"
        "    marqueeSize.style.display = 'block';\n"
        "    marqueeSize.style.left = Math.max(6, Math.min(Math.max(6, vw - 90), right - 64)) + 'px';\n"
        "    marqueeSize.style.top = Math.max(6, Math.min(Math.max(6, vh - 26), bottom + 6)) + 'px';\n"
        "  }\n"
        "\n"
        "  function renderPins() {\n"
        "    ensureOverlay();\n"
        "    pinLayer.innerHTML = '';\n"
        "    var sx = window.scrollX || 0;\n"
        "    var sy = window.scrollY || 0;\n"
        "    var vw = window.innerWidth || 0;\n"
        "    var vh = window.innerHeight || 0;\n"
        "    for (var i = 0; i < pins.length; i++) {\n"
        "      (function(pin) {\n"
        "        var isRegion = pin.type === 'region';\n"
        "        var isStale = false;\n"
        "        var bx = 0, by = 0, bw = 0, bh = 0;\n"
        "        var pinX = 0, pinY = 0;\n"
        "        if (isRegion) {\n"
        "          var pr = pin.pageRect;\n"
        "          if (!pr) return;\n"
        "          bx = pr.x - sx;\n"
        "          by = pr.y - sy;\n"
        "          bw = pr.width;\n"
        "          bh = pr.height;\n"
        "          if (bx + bw < -24 || by + bh < -24 || bx > vw + 24 || by > vh + 24) return;\n"
        "          var rbox = document.createElement('div');\n"
        "          rbox.className = 'sf-insp-region-box' + (pin.id === activePinId ? ' active' : '');\n"
        "          rbox.setAttribute('data-sf-ui', '1');\n"
        "          rbox.style.left = bx + 'px';\n"
        "          rbox.style.top = by + 'px';\n"
        "          rbox.style.width = bw + 'px';\n"
        "          rbox.style.height = bh + 'px';\n"
        "          pinLayer.appendChild(rbox);\n"
        "          pinX = bx + bw;\n"
        "          pinY = by;\n"
        "        } else {\n"
        "          var target = pin.selector ? __sfResolveSelector(pin.selector, pin.shadowHostSelectors) : null;\n"
        "          if (target) {\n"
        "            var r = target.getBoundingClientRect();\n"
        "            if (r.width === 0 && r.height === 0) return;\n"
        "            pinX = r.right - 2;\n"
        "            pinY = r.top + 2;\n"
        "          } else if (pin.pageRect) {\n"
        "            isStale = true;\n"
        "            pinX = (pin.pageRect.x + pin.pageRect.width) - sx;\n"
        "            pinY = pin.pageRect.y - sy;\n"
        "          } else {\n"
        "            return;\n"
        "          }\n"
        "        }\n"
        "        if (pinX < -24 || pinY < -24 || pinX > vw + 24 || pinY > vh + 24) return;\n"
        "        var clampedX = Math.max(14, Math.min(Math.max(14, vw - 14), pinX));\n"
        "        var clampedY = Math.max(14, Math.min(Math.max(14, vh - 14), pinY));\n"
        "        var dot = document.createElement('div');\n"
        "        dot.className = 'sf-insp-pin' + (pin.id === activePinId ? ' active' : '') + (isStale ? ' is-stale' : '');\n"
        "        dot.setAttribute('data-sf-ui', '1');\n"
        "        dot.textContent = String(pin.index);\n"
        "        dot.title = '#' + pin.index + ' ' + (pin.comment || pin.selector || 'Region');\n"
        "        dot.style.left = clampedX + 'px';\n"
        "        dot.style.top = clampedY + 'px';\n"
        "        dot.addEventListener('pointerdown', function(ev) {\n"
        "          ev.preventDefault();\n"
        "          ev.stopPropagation();\n"
        "        }, true);\n"
        "        dot.addEventListener('click', function(ev) {\n"
        "          ev.preventDefault();\n"
        "          ev.stopPropagation();\n"
        "          post('pin-clicked', { id: pin.id, clientX: clampedX, clientY: clampedY, viewport: currentViewport() });\n"
        "        }, true);\n"
        "        pinLayer.appendChild(dot);\n"
        "      })(pins[i]);\n"
        "    }\n"
        "  }\n"
        "\n"
        "  function cancelActiveDrag() {\n"
        "    if (ptrState.pointerId !== null) {\n"
        "      try { document.documentElement.releasePointerCapture(ptrState.pointerId); } catch (_) {}\n"
        "    }\n"
        "    ptrState.phase = 'idle';\n"
        "    ptrState.pointerId = null;\n"
        "    hideMarquee();\n"
        "  }\n"
        "\n"
        "  var moveRaf = 0;\n"
        "  var hoverX = 0, hoverY = 0;\n"
        "  var scrollRaf = 0;\n"
        "\n"
        "  function onPointerDown(e) {\n"
        "    if (!selectMode || e.button !== 0) return;\n"
        "    if (e.target && e.target.closest && e.target.closest('[data-sf-ui=\"1\"]')) return;\n"
        "    e.preventDefault();\n"
        "    e.stopPropagation();\n"
        "    suppressClickUntil = Date.now() + 500;\n"
        "    selectionLocked = false;\n"
        "    ptrState.phase = 'pressing';\n"
        "    ptrState.pointerId = e.pointerId;\n"
        "    ptrState.startX = e.clientX;\n"
        "    ptrState.startY = e.clientY;\n"
        "    ptrState.curX = e.clientX;\n"
        "    ptrState.curY = e.clientY;\n"
        "    try { document.documentElement.setPointerCapture(e.pointerId); } catch (_) {}\n"
        "  }\n"
        "\n"
        "  function onPointerMove(e) {\n"
        "    if (!selectMode) return;\n"
        "    if (ptrState.phase === 'pressing' || ptrState.phase === 'dragging') {\n"
        "      if (ptrState.pointerId !== null && e.pointerId !== ptrState.pointerId) return;\n"
        "      e.preventDefault();\n"
        "      e.stopPropagation();\n"
        "      ptrState.curX = e.clientX;\n"
        "      ptrState.curY = e.clientY;\n"
        "      var dist = Math.hypot(e.clientX - ptrState.startX, e.clientY - ptrState.startY);\n"
        "      if (ptrState.phase === 'pressing' && dist >= DRAG_THRESHOLD_PX) {\n"
        "        ptrState.phase = 'dragging';\n"
        "        hideHover();\n"
        "      }\n"
        "      if (ptrState.phase === 'dragging') {\n"
        "        updateMarqueeVisual(ptrState.startX, ptrState.startY, ptrState.curX, ptrState.curY);\n"
        "      }\n"
        "      return;\n"
        "    }\n"
        "    if (selectionLocked) return;\n"
        "    hoverX = e.clientX; hoverY = e.clientY;\n"
        "    if (moveRaf) return;\n"
        "    moveRaf = requestAnimationFrame(function() {\n"
        "      moveRaf = 0;\n"
        "      if (!selectMode || selectionLocked || ptrState.phase !== 'idle') return;\n"
        "      var hit = __sfDeepElementFromPoint(hoverX, hoverY);\n"
        "      if (!hit || (hit.closest && hit.closest('[data-sf-ui=\"1\"]'))) return;\n"
        "      if (hit !== lastHovered) {\n"
        "        lastHovered = hit;\n"
        "        showBoxForEl(hit, false);\n"
        "      }\n"
        "    });\n"
        "  }\n"
        "\n"
        "  function onPointerUp(e) {\n"
        "    if (ptrState.phase === 'idle') return;\n"
        "    if (ptrState.pointerId !== null && e.pointerId !== ptrState.pointerId) return;\n"
        "    e.preventDefault();\n"
        "    e.stopPropagation();\n"
        "    var phase = ptrState.phase;\n"
        "    var sx = ptrState.startX, sy = ptrState.startY;\n"
        "    var ex = e.clientX, ey = e.clientY;\n"
        "    cancelActiveDrag();\n"
        "    suppressClickUntil = Date.now() + 500;\n"
        "    if (!selectMode) return;\n"
        "\n"
        "    if (phase === 'dragging') {\n"
        "      var left = Math.min(sx, ex);\n"
        "      var top = Math.min(sy, ey);\n"
        "      var w = Math.abs(ex - sx);\n"
        "      var h = Math.abs(ey - sy);\n"
        "      var regionInfo = __sfExtractRegionInfo(left, top, w, h, 12);\n"
        "      regionInfo.url = cleanUrlForDisplay(window.location.href);\n"
        "      selectionLocked = true;\n"
        "      showBoxForRect(\n"
        "        { left: regionInfo.rect.x, top: regionInfo.rect.y, width: regionInfo.rect.width, height: regionInfo.rect.height },\n"
        "        'Region  ' + regionInfo.rect.width + '×' + regionInfo.rect.height,\n"
        "        true\n"
        "      );\n"
        "      post('region-picked', {\n"
        "        target: regionInfo,\n"
        "        clientX: regionInfo.rect.x + regionInfo.rect.width,\n"
        "        clientY: regionInfo.rect.y,\n"
        "        viewport: currentViewport()\n"
        "      });\n"
        "      return;\n"
        "    }\n"
        "\n"
        "    // Click (< 8px drag): select deepest element\n"
        "    var hit = __sfDeepElementFromPoint(ex, ey) || e.target;\n"
        "    var info = __sfExtractElementInfo(hit);\n"
        "    if (!info) return;\n"
        "    info.url = cleanUrlForDisplay(window.location.href);\n"
        "    selectionLocked = true;\n"
        "    showBoxForEl(hit, true);\n"
        "    post('element-picked', {\n"
        "      target: info,\n"
        "      clientX: ex,\n"
        "      clientY: ey,\n"
        "      viewport: currentViewport()\n"
        "    });\n"
        "  }\n"
        "\n"
        "  function onPointerCancel() {\n"
        "    cancelActiveDrag();\n"
        "  }\n"
        "\n"
        "  function onClickSuppress(e) {\n"
        "    if (!selectMode && Date.now() >= suppressClickUntil) return;\n"
        "    if (e.target && e.target.closest && e.target.closest('[data-sf-ui=\"1\"]')) return;\n"
        "    e.preventDefault();\n"
        "    e.stopPropagation();\n"
        "    if (e.stopImmediatePropagation) e.stopImmediatePropagation();\n"
        "  }\n"
        "\n"
        "  function onKeyDown(e) {\n"
        "    if (e.key === 'Escape') {\n"
        "      if (ptrState.phase !== 'idle') {\n"
        "        e.preventDefault();\n"
        "        cancelActiveDrag();\n"
        "        return;\n"
        "      }\n"
        "      if (selectionLocked) {\n"
        "        selectionLocked = false;\n"
        "        hideHover();\n"
        "        post('selection-cleared', {});\n"
        "        return;\n"
        "      }\n"
        "      if (selectMode) {\n"
        "        selectMode = false;\n"
        "        document.documentElement.classList.remove('sf-select-active');\n"
        "        hideHover();\n"
        "        post('mode-changed', { selectMode: false });\n"
        "      }\n"
        "      return;\n"
        "    }\n"
        "    if (e.code === 'Space' && !e.repeat) {\n"
        "      var t = (e.target && e.target.tagName || '').toLowerCase();\n"
        "      if (t !== 'input' && t !== 'textarea' && t !== 'select' && !(e.target && e.target.isContentEditable)) {\n"
        "        post('canvas-space', { active: true });\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "\n"
        "  function onKeyUp(e) {\n"
        "    if (e.code === 'Space') {\n"
        "      post('canvas-space', { active: false });\n"
        "    }\n"
        "  }\n"
        "\n"
        "  window.addEventListener('pointerdown', onPointerDown, true);\n"
        "  window.addEventListener('pointermove', onPointerMove, true);\n"
        "  window.addEventListener('pointerup', onPointerUp, true);\n"
        "  window.addEventListener('pointercancel', onPointerCancel, true);\n"
        "  window.addEventListener('click', onClickSuppress, true);\n"
        "  window.addEventListener('keydown', onKeyDown, true);\n"
        "  window.addEventListener('keyup', onKeyUp, true);\n"
        "  window.addEventListener('wheel', function(ev) {\n"
        "    if (ev.ctrlKey || ev.metaKey) {\n"
        "      ev.preventDefault();\n"
        "      post('canvas-wheel', {\n"
        "        clientX: ev.clientX,\n"
        "        clientY: ev.clientY,\n"
        "        deltaY: ev.deltaY,\n"
        "        ctrlKey: Boolean(ev.ctrlKey),\n"
        "        metaKey: Boolean(ev.metaKey),\n"
        "        viewport: currentViewport()\n"
        "      });\n"
        "    }\n"
        "  }, { passive: false, capture: true });\n"
        "  window.addEventListener('scroll', function() {\n"
        "    if (!pins.length || scrollRaf) return;\n"
        "    scrollRaf = requestAnimationFrame(function() { scrollRaf = 0; renderPins(); });\n"
        "  }, true);\n"
        "  window.addEventListener('resize', function() { if (pins.length) renderPins(); });\n"
        "\n"
        "  // SPA URL change sync (pushState / replaceState / popstate / hashchange)\n"
        "  var lastEmittedUrl = cleanUrlForDisplay(window.location.href);\n"
        "  function emitUrlChangeIfNeeded() {\n"
        "    var cur = cleanUrlForDisplay(window.location.href);\n"
        "    if (cur !== lastEmittedUrl) {\n"
        "      lastEmittedUrl = cur;\n"
        "      post('url-changed', { url: cur, title: document.title || '' });\n"
        "      if (pins.length) setTimeout(renderPins, 120);\n"
        "    }\n"
        "  }\n"
        "  try {\n"
        "    var origPush = history.pushState;\n"
        "    if (typeof origPush === 'function') {\n"
        "      history.pushState = function() {\n"
        "        var r = origPush.apply(this, arguments);\n"
        "        emitUrlChangeIfNeeded();\n"
        "        return r;\n"
        "      };\n"
        "    }\n"
        "    var origReplace = history.replaceState;\n"
        "    if (typeof origReplace === 'function') {\n"
        "      history.replaceState = function() {\n"
        "        var r = origReplace.apply(this, arguments);\n"
        "        emitUrlChangeIfNeeded();\n"
        "        return r;\n"
        "      };\n"
        "    }\n"
        "  } catch (_) {}\n"
        "  window.addEventListener('popstate', emitUrlChangeIfNeeded);\n"
        "  window.addEventListener('hashchange', emitUrlChangeIfNeeded);\n"
        "\n"
        "  // Forward runtime console errors to Workspace Preview toolbar\n"
        "  var origErr = console.error;\n"
        "  console.error = function() {\n"
        "    try {\n"
        "      var msg = Array.prototype.map.call(arguments, function(a) {\n"
        "        if (a && a.stack) return String(a.stack).slice(0, 400);\n"
        "        if (typeof a === 'object') { try { return JSON.stringify(a).slice(0, 300); } catch (_) { return String(a); } }\n"
        "        return String(a);\n"
        "      }).join(' ');\n"
        "      post('console-error', { level: 'error', message: msg.slice(0, 600), url: cleanUrlForDisplay(window.location.href), ts: Date.now() });\n"
        "    } catch (_) {}\n"
        "    return origErr.apply(console, arguments);\n"
        "  };\n"
        "  window.addEventListener('error', function(ev) {\n"
        "    post('console-error', {\n"
        "      level: 'error',\n"
        "      message: String(ev.message || 'Uncaught Error') + (ev.filename ? ' (' + ev.filename + ':' + ev.lineno + ')' : ''),\n"
        "      url: cleanUrlForDisplay(window.location.href),\n"
        "      ts: Date.now()\n"
        "    });\n"
        "  });\n"
        "  window.addEventListener('unhandledrejection', function(ev) {\n"
        "    var reason = ev.reason && (ev.reason.stack || ev.reason.message || String(ev.reason)) || 'Unhandled Promise Rejection';\n"
        "    post('console-error', { level: 'error', message: String(reason).slice(0, 600), url: cleanUrlForDisplay(window.location.href), ts: Date.now() });\n"
        "  });\n"
        "\n"
        "  window.addEventListener('message', function(e) {\n"
        "    if (!CFG.dashboardOrigin || e.origin !== CFG.dashboardOrigin || e.source !== window.parent) return;\n"
        "    var msg = e.data;\n"
        "    if (!msg || typeof msg !== 'object' || msg.target !== 'sf-preview-inspector') return;\n"
        "    var p = msg.payload || {};\n"
        "    if (Number(msg.bridgeVer) !== CFG.bridgeVer) return;\n"
        "    if (typeof msg.gen !== 'number' || typeof msg.challenge !== 'string') return;\n"
        "    if (p.gen !== undefined && Number(p.gen) !== msg.gen) return;\n"
        "    if (p.challenge !== undefined && String(p.challenge) !== msg.challenge) return;\n"
        "    if (msg.type === 'ping') {\n"
        "      if (!msg.gen || !msg.challenge) return;\n"
        "      activeGen = msg.gen;\n"
        "      activeChallenge = msg.challenge;\n"
        "      ensureOverlay();\n"
        "      post('ready', {\n"
        "        url: cleanUrlForDisplay(window.location.href),\n"
        "        title: document.title || '',\n"
        "        viewport: currentViewport()\n"
        "      });\n"
        "      return;\n"
        "    }\n"
        "    if (!activeGen || !activeChallenge) return;\n"
        "    if (msg.gen !== activeGen || msg.challenge !== activeChallenge) return;\n"
        "    if (msg.type === 'set-mode') {\n"
        "      selectMode = Boolean(p.selectMode);\n"
        "      document.documentElement.classList.toggle('sf-select-active', selectMode);\n"
        "      if (!selectMode) {\n"
        "        cancelActiveDrag();\n"
        "        selectionLocked = false;\n"
        "        lastHovered = null;\n"
        "        hideHover();\n"
        "      } else {\n"
        "        ensureOverlay();\n"
        "      }\n"
        "    } else if (msg.type === 'lock-selection') {\n"
        "      selectionLocked = Boolean(p.locked);\n"
        "      if (!selectionLocked && !selectMode) hideHover();\n"
        "    } else if (msg.type === 'render-pins') {\n"
        "      pins = Array.isArray(p.pins) ? p.pins : [];\n"
        "      activePinId = String(p.activeId || '');\n"
        "      renderPins();\n"
        "    } else if (msg.type === 'highlight-target') {\n"
        "      if (p.type === 'region' && p.pageRect) {\n"
        "        if (p.scroll) {\n"
        "          window.scrollTo({ left: Math.max(0, p.pageRect.x - 40), top: Math.max(0, p.pageRect.y - 80), behavior: 'smooth' });\n"
        "        }\n"
        "        setTimeout(function() {\n"
        "          var nsx = window.scrollX || 0, nsy = window.scrollY || 0;\n"
        "          showBoxForRect(\n"
        "            { left: p.pageRect.x - nsx, top: p.pageRect.y - nsy, width: p.pageRect.width, height: p.pageRect.height },\n"
        "            'Region  ' + p.pageRect.width + '×' + p.pageRect.height,\n"
        "            true\n"
        "          );\n"
        "          renderPins();\n"
        "        }, p.scroll ? 260 : 0);\n"
        "        return;\n"
        "      }\n"
        "      var sel = p.selector;\n"
        "      if (!sel) { hideHover(); return; }\n"
        "      var node = __sfResolveSelector(sel, p.shadowHostSelectors);\n"
        "      if (node) {\n"
        "        if (p.scroll) node.scrollIntoView({ behavior: 'smooth', block: 'center' });\n"
        "        setTimeout(function() { showBoxForEl(node, true); renderPins(); }, p.scroll ? 260 : 0);\n"
        "      }\n"
        "    } else if (msg.type === 'select-ancestor') {\n"
        "      var aNode = __sfResolveSelector(p.selector, p.shadowHostSelectors);\n"
        "      if (!aNode) {\n"
        "        post('bridge-error', { op: 'select-ancestor', error: 'Không tìm thấy phần tử cha trong DOM' });\n"
        "        return;\n"
        "      }\n"
        "      var aInfo = __sfExtractElementInfo(aNode);\n"
        "      if (!aInfo) return;\n"
        "      aInfo.url = cleanUrlForDisplay(window.location.href);\n"
        "      selectionLocked = true;\n"
        "      showBoxForEl(aNode, true);\n"
        "      post('element-picked', {\n"
        "        target: aInfo,\n"
        "        clientX: aInfo.rect.x + aInfo.rect.width,\n"
        "        clientY: aInfo.rect.y,\n"
        "        viewport: currentViewport()\n"
        "      });\n"
        "    } else if (msg.type === 'clear-highlight') {\n"
        "      selectionLocked = false;\n"
        "      hideHover();\n"
        "    } else if (msg.type === 'nav-action') {\n"
        "      if (p.action === 'back') history.back();\n"
        "      else if (p.action === 'forward') history.forward();\n"
        "      else if (p.action === 'reload') window.location.reload();\n"
        "    }\n"
        "  });\n"
        "\n"
        "  function notifyBoot() {\n"
        "    ensureOverlay();\n"
        "    postRaw('boot', { bridgeVer: CFG.bridgeVer });\n"
        "  }\n"
        "  if (document.readyState === 'loading') {\n"
        "    document.addEventListener('DOMContentLoaded', notifyBoot, { once: true });\n"
        "  } else {\n"
        "    notifyBoot();\n"
        "  }\n"
        "})();\n"
    )


def build_inspector_asset_tags(
    proxy_port: int,
    original_origin: str,
    *,
    dashboard_origin: str = "",
    isolated_origin: str = "",
    script_nonce: str = "",
    style_nonce: str = "",
) -> tuple[str, str]:
    """Return (css_link_tag, js_script_tag) using mandatory absolute isolated_origin URLs (immune to <base>)."""
    clean_dash = _normalize_origin(dashboard_origin)
    clean_iso = _normalize_origin(isolated_origin)
    if not clean_iso:
        raise ValueError("Valid isolated_origin is required to inject external inspector assets")
    css_url = f"{clean_iso}{INSPECTOR_CSS_PATH}?v={INSPECTOR_ASSET_VERSION}"
    js_url = f"{clean_iso}{INSPECTOR_JS_PATH}?v={INSPECTOR_ASSET_VERSION}"

    style_nonce_attr = f' nonce="{html.escape(style_nonce, quote=True)}"' if style_nonce else ""
    script_nonce_attr = f' nonce="{html.escape(script_nonce, quote=True)}"' if script_nonce else ""

    css_tag = (
        f'<link rel="stylesheet" href="{html.escape(css_url, quote=True)}" '
        f'data-sf-ui="1"{style_nonce_attr}>'
    )
    js_tag = (
        f'<script src="{html.escape(js_url, quote=True)}" '
        f'data-sf-inspector="1" '
        f'data-sf-port="{int(proxy_port)}" '
        f'data-sf-origin="{html.escape(str(original_origin or ""), quote=True)}" '
        f'data-sf-dashboard-origin="{html.escape(clean_dash, quote=True)}" '
        f'data-sf-bridge-ver="{INSPECTOR_ASSET_VERSION}"'
        f'{script_nonce_attr}></script>'
    )
    return css_tag, js_tag


# ── Local Port & Project Extension Discovery ───────────────────────────────────

def _get_blocked_local_ports() -> set[int]:
    blocked: set[int] = ssrf_policy.get_reserved_control_ports(include_ai_gateways=True)
    mgr = globals().get("_CDP_MANAGER")
    if mgr is not None:
        try:
            cdp_port = mgr.active_debug_port()
            if cdp_port:
                blocked.add(int(cdp_port))
        except Exception:
            pass
    return blocked


def validate_local_port(port: Any) -> int:
    try:
        p = int(port)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid local port") from exc
    if p < 1024 or p > 65535:
        raise ValueError(f"Port {p} out of allowed local dev range (1024..65535)")
    if p in _get_blocked_local_ports():
        raise ValueError(f"Port {p} is reserved and cannot be proxied")
    return p


def _extract_project_port_hints(project_dir: Path | None) -> list[int]:
    if not project_dir or not project_dir.is_dir():
        return []
    found: list[int] = []
    pkg = project_dir / "package.json"
    if pkg.is_file():
        try:
            text = pkg.read_text(encoding="utf-8", errors="ignore")[:32000]
            data = json.loads(text)
            scripts = data.get("scripts") if isinstance(data, dict) else {}
            if isinstance(scripts, dict):
                blob = " ".join(str(v) for v in scripts.values())
                for m in re.findall(r"(?:--port|-p|PORT=)\s*=?\s*(\d{4,5})", blob):
                    p = int(m)
                    if 1024 <= p <= 65535 and p not in found:
                        found.append(p)
        except Exception:
            pass
    for wf in ("wrangler.toml", "wrangler.jsonc", "wrangler.json"):
        wp = project_dir / wf
        if wp.is_file():
            try:
                wtext = wp.read_text(encoding="utf-8", errors="ignore")[:16000]
                for m in re.findall(r"\bport\s*[:=]\s*(\d{4,5})", wtext):
                    p = int(m)
                    if 1024 <= p <= 65535 and p not in found:
                        found.append(p)
            except Exception:
                pass
    return found[:8]


def _probe_single_port(port: int, project_hints: set[int]) -> dict[str, Any] | None:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.14):
            pass
    except OSError:
        return None

    title = ""
    is_http = False
    try:
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=0.35)) as conn:
            conn.request("GET", "/", headers={"Host": f"127.0.0.1:{port}", "Accept": "text/html,*/*"})
            with conn.getresponse() as resp:
                is_http = True
                ctype = (resp.getheader("Content-Type") or "").lower()
                chunk = resp.read(6144)
        if "html" in ctype or b"<title" in chunk.lower():
            m = re.search(rb"<title[^>]*>(.*?)</title>", chunk, flags=re.IGNORECASE | re.DOTALL)
            if m:
                title = re.sub(r"\s+", " ", m.group(1).decode("utf-8", errors="ignore")).strip()[:80]
    except Exception:
        pass

    return {
        "port": port,
        "url": f"http://127.0.0.1:{port}/",
        "title": title or (f"Local Server :{port}" if is_http else f"TCP :{port}"),
        "is_http": is_http,
        "from_project": port in project_hints,
    }


_PORTS_CACHE_LOCK = threading.Lock()
_PORTS_CACHE: dict[tuple[str, tuple[int, ...]], tuple[float, list[dict[str, Any]]]] = {}
_PORTS_CACHE_TTL = 4.0
_WS_EXT_CACHE_LOCK = threading.Lock()
_WS_EXT_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_WS_EXT_CACHE_TTL = 60.0
_LOCALE_MSG_CACHE: dict[str, dict[str, Any]] = {}
_CHROME_BIN_CACHED: tuple[bool, str | None] = (False, None)


def _xor_mask_fast(payload: bytes, mask: bytes) -> bytes:
    """Fast C-level big-integer XOR masking (~50-100x faster than Python byte-by-byte loop)."""
    n = len(payload)
    if n == 0:
        return b""
    full_mask = (mask * ((n + 3) // 4))[:n]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(full_mask, "big")).to_bytes(n, "big")


def discover_local_dev_ports(
    project_dir: Path | None = None,
    *,
    exclude_ports: set[int] | None = None,
) -> list[dict[str, Any]]:
    excl = exclude_ports or set()
    cache_key = (str(project_dir) if project_dir else "", tuple(sorted(excl)))
    now = time.monotonic()
    with _PORTS_CACHE_LOCK:
        hit = _PORTS_CACHE.get(cache_key)
        if hit and (now - hit[0]) < _PORTS_CACHE_TTL:
            return [dict(item) for item in hit[1]]
    hints = _extract_project_port_hints(project_dir)
    hint_set = set(hints)
    ordered_ports: list[int] = []
    for p in list(hints) + list(DEFAULT_DEV_PORTS):
        if p not in excl and p not in ordered_ports:
            ordered_ports.append(p)

    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=12) as pool:
        futs = [pool.submit(_probe_single_port, p, hint_set) for p in ordered_ports]
        for fut in futs:
            item = fut.result()
            if item:
                results.append(item)

    results.sort(key=lambda r: (not r["from_project"], not r["is_http"], r["port"]))
    with _PORTS_CACHE_LOCK:
        _PORTS_CACHE[cache_key] = (time.monotonic(), results)
        if len(_PORTS_CACHE) > 16:
            _PORTS_CACHE.clear()
    return [dict(item) for item in results]


def _resolve_manifest_msg(ext_dir: Path, raw: str) -> str:
    """Resolve Chrome i18n placeholder like __MSG_app_name__ from _locales if present (cached)."""
    text = str(raw or "").strip()
    m = re.fullmatch(r"__MSG_([A-Za-z0-9_@]+)__", text)
    if not m:
        return text
    key = m.group(1)
    for loc in ("en", "en_US", "vi", "zh_CN"):
        loc_file = ext_dir / "_locales" / loc / "messages.json"
        lkey = str(loc_file)
        loc_data = _LOCALE_MSG_CACHE.get(lkey)
        if loc_data is None:
            if loc_file.is_file():
                try:
                    loc_data = json.loads(loc_file.read_text(encoding="utf-8", errors="ignore")[:128000])
                    if not isinstance(loc_data, dict):
                        loc_data = {}
                except Exception:
                    loc_data = {}
            else:
                loc_data = {}
            if len(_LOCALE_MSG_CACHE) > 128:
                _LOCALE_MSG_CACHE.clear()
            _LOCALE_MSG_CACHE[lkey] = loc_data
        if loc_data:
            entry = loc_data.get(key) or loc_data.get(key.lower())
            if isinstance(entry, dict) and entry.get("message"):
                return str(entry["message"]).strip()
    return text


def read_extension_manifest(
    ext_dir: Path,
    *,
    rel_path: str = "",
    project_slug: str = "",
    category: str = "",
) -> dict[str, Any] | None:
    """Parse manifest.json in ext_dir and return structured extension metadata, or None if invalid."""
    mfile = ext_dir / "manifest.json"
    if not ext_dir.is_dir() or not mfile.is_file():
        return None
    try:
        data = json.loads(mfile.read_text(encoding="utf-8", errors="ignore")[:64000])
    except Exception:
        return None
    if not isinstance(data, dict) or "manifest_version" not in data:
        return None
    mv = data.get("manifest_version")
    if mv not in (2, 3):
        return None

    abs_dir = ext_dir.resolve()
    path_label = rel_path if rel_path else str(abs_dir)
    path_low = path_label.lower()
    is_built = any(tok in path_low for tok in BUILT_DIR_HINTS)

    action = data.get("action") or data.get("browser_action") or data.get("page_action") or {}
    has_action = bool("action" in data or "browser_action" in data or "page_action" in data)
    default_popup = str(action.get("default_popup") or "").lstrip("/") if isinstance(action, dict) else ""
    side_panel = data.get("side_panel") if isinstance(data.get("side_panel"), dict) else {}
    default_sidepanel = str(side_panel.get("default_path") or "").lstrip("/")
    options_page = str(data.get("options_page") or "").lstrip("/")
    if not options_page and isinstance(data.get("options_ui"), dict):
        options_page = str(data["options_ui"].get("page") or "").lstrip("/")

    raw_name = str(data.get("name") or abs_dir.name)
    resolved_name = _resolve_manifest_msg(abs_dir, raw_name) or abs_dir.name
    raw_desc = str(data.get("description") or "")
    resolved_desc = _resolve_manifest_msg(abs_dir, raw_desc) if raw_desc else ""

    return {
        "path": path_label,
        "abs_path": str(abs_dir),
        "project": project_slug,
        "category": category,
        "name": resolved_name[:80],
        "description": resolved_desc[:160],
        "version": str(data.get("version") or ""),
        "manifest_version": mv,
        "default_popup": default_popup,
        "side_panel": default_sidepanel,
        "options_page": options_page,
        "has_action": has_action,
        "has_content_scripts": bool(data.get("content_scripts")),
        "is_built": is_built,
    }


def discover_project_extensions(
    project_dir: Path | None,
    *,
    project_slug: str = "",
    category: str = "",
) -> list[dict[str, Any]]:
    """Find unpacked Chrome Extension directories (containing manifest.json) inside a project."""
    if not project_dir or not project_dir.is_dir():
        return []
    base = project_dir.resolve()
    found: list[dict[str, Any]] = []

    for dp, dnames, fnames in os.walk(base):
        cur_path = Path(dp)
        try:
            rel_parts = cur_path.relative_to(base).parts
        except ValueError:
            dnames[:] = []
            continue
        if len(rel_parts) > 5:
            dnames[:] = []
            continue
        dnames[:] = sorted(
            d for d in dnames
            if d not in EXTENSION_SKIP_DIRS and not d.startswith(".chrome-")
        )
        if "manifest.json" not in fnames:
            continue
        rel_dir = cur_path.relative_to(base).as_posix()
        meta = read_extension_manifest(
            cur_path,
            rel_path="." if rel_dir == "." else rel_dir,
            project_slug=project_slug,
            category=category,
        )
        if not meta:
            continue
        found.append(meta)
        if len(found) >= 12:
            break

    found.sort(key=lambda x: (not x["is_built"], len(x["path"]), x["path"]))
    return found


def discover_workspace_extensions(sf_root: Path, current_project: str = "") -> list[dict[str, Any]]:
    """Discover unpacked Chrome Extensions across all SoftwareFactory projects (parallel + 60s TTL cache)."""
    cache_key = str(sf_root.resolve())
    now = time.monotonic()
    cached_base: list[dict[str, Any]] | None = None
    with _WS_EXT_CACHE_LOCK:
        hit = _WS_EXT_CACHE.get(cache_key)
        if hit and (now - hit[0]) < _WS_EXT_CACHE_TTL:
            cached_base = hit[1]

    if cached_base is None:
        projects_dir = sf_root / "projects"
        if not projects_dir.is_dir():
            return []
        targets: list[tuple[Path, str, str]] = []
        try:
            cat_dirs = sorted(p for p in projects_dir.iterdir() if p.is_dir() and not p.name.startswith("."))
        except OSError:
            return []
        for cat in cat_dirs:
            try:
                for proj in sorted(p for p in cat.iterdir() if p.is_dir() and not p.name.startswith(".")):
                    targets.append((proj, proj.name, cat.name))
            except OSError:
                continue
        raw_found: list[dict[str, Any]] = []
        seen_abs: set[str] = set()
        if targets:
            with ThreadPoolExecutor(max_workers=min(6, len(targets))) as pool:
                futs = [
                    pool.submit(discover_project_extensions, proj, project_slug=slug, category=cat_name)
                    for proj, slug, cat_name in targets
                ]
                for fut in futs:
                    for ext in fut.result():
                        ap = ext.get("abs_path") or ""
                        if ap and ap in seen_abs:
                            continue
                        if ap:
                            seen_abs.add(ap)
                        raw_found.append(ext)
                        if len(raw_found) >= 40:
                            break
                    if len(raw_found) >= 40:
                        break
        cached_base = raw_found
        with _WS_EXT_CACHE_LOCK:
            _WS_EXT_CACHE[cache_key] = (time.monotonic(), cached_base)

    found = [
        {**ext, "from_current_project": bool(current_project and ext.get("project") == current_project)}
        for ext in cached_base
    ]
    found.sort(
        key=lambda x: (
            not x.get("from_current_project", False),
            not x.get("is_built", False),
            x.get("project", ""),
            len(x.get("path", "")),
            x.get("path", ""),
        )
    )
    return found


def resolve_safe_extension_dir(project_dir: Path, rel_path: str) -> Path:
    """Validate that rel_path stays inside project_dir and contains a valid manifest.json."""
    base = project_dir.resolve()
    clean = (rel_path or ".").strip().lstrip("/")
    if ".." in clean.split("/") or "\x00" in clean:
        raise ValueError("Invalid extension path")
    target = (base / clean).resolve() if clean and clean != "." else base
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise ValueError("Extension path escapes project root") from exc
    manifest = target / "manifest.json"
    if not target.is_dir() or not manifest.is_file():
        raise ValueError(f"manifest.json not found in {rel_path}")
    return target


def resolve_safe_unpacked_extension_dir(
    sf_root: Path,
    *,
    project_dir: Path | None = None,
    project_slug: str = "",
    ext_path: str = "",
) -> tuple[Path, dict[str, Any]]:
    """Resolve either a project-relative extension folder OR an absolute unpacked folder under WD_BLACK."""
    raw = (ext_path or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError("Extension path is required")
    if ".." in Path(raw).parts:
        raise ValueError("Invalid extension path (parent traversal not allowed)")

    if raw.startswith("/"):
        allowed_roots = [sf_root.resolve()]
        if WD_BLACK_ROOT.is_dir():
            allowed_roots.append(WD_BLACK_ROOT.resolve())
        target = Path(raw).resolve()
        in_allowed = False
        for ar in allowed_roots:
            try:
                target.relative_to(ar)
                in_allowed = True
                break
            except ValueError:
                continue
        if not in_allowed:
            raise ValueError("Custom extension path must be inside /Volumes/WD_BLACK or SoftwareFactory")
        if not target.is_dir() or not (target / "manifest.json").is_file():
            raise ValueError(f"manifest.json not found in {raw}")

        rel_display = str(target)
        inferred_project = project_slug
        inferred_category = ""
        try:
            rel_sf = target.relative_to((sf_root / "projects").resolve()).parts
            if len(rel_sf) >= 2:
                inferred_category = rel_sf[0]
                inferred_project = rel_sf[1]
                rel_display = "/".join(rel_sf[2:]) or "."
        except ValueError:
            pass
        meta = read_extension_manifest(
            target,
            rel_path=rel_display,
            project_slug=inferred_project,
            category=inferred_category,
        )
        if not meta:
            raise ValueError(f"Invalid Chrome extension manifest.json in {raw}")
        return target, meta

    # Relative path inside project_dir (or sf_root when no project specified)
    base_dir = project_dir if project_dir is not None else sf_root
    target = resolve_safe_extension_dir(base_dir, raw)
    meta = read_extension_manifest(target, rel_path=raw, project_slug=project_slug)
    if not meta:
        raise ValueError(f"Invalid Chrome extension manifest.json in {raw}")
    return target, meta


# ── Safe Localhost HTTP Reverse Proxy (Fast Preview Mode) ──────────────────────

def _strip_csp_frame_ancestors(csp_value: str) -> str:
    policies = [p.strip() for p in str(csp_value or "").split(",") if p.strip()]
    cleaned_policies: list[str] = []
    for policy in policies:
        directives = [d.strip() for d in policy.split(";") if d.strip()]
        kept = [d for d in directives if not d.lower().startswith("frame-ancestors")]
        if kept:
            cleaned_policies.append("; ".join(kept))
    return ", ".join(cleaned_policies)


def _prepare_single_csp_policy(
    policy: str,
    *,
    isolated_origin: str = "",
    nonce: str = "",
) -> dict[str, Any]:
    """
    Adapt one CSP policy to allow ONLY SoftwareFactory's external inspector assets without
    broadening upstream policy (never appends bare 'self', never adds 'unsafe-inline',
    never adds nonces to non-strict-dynamic policies).
    """
    clean_iso = _normalize_origin(isolated_origin)
    js_url = f"{clean_iso}{INSPECTOR_JS_PATH}" if clean_iso else ""
    css_url = f"{clean_iso}{INSPECTOR_CSS_PATH}" if clean_iso else ""
    js_url_l = js_url.lower()
    css_url_l = css_url.lower()

    parsed_dirs: list[tuple[str, list[str]]] = []
    seen_names: set[str] = set()
    for raw_dir in str(policy or "").split(";"):
        seg = raw_dir.strip()
        if not seg:
            continue
        parts = seg.split()
        name = parts[0].lower()
        if name == "frame-ancestors":
            continue
        # Per CSP3 §2.2.1, duplicate directives in the same policy are ignored (first wins)
        if name in seen_names:
            continue
        seen_names.add(name)
        parsed_dirs.append((name, parts[1:]))

    dir_map: dict[str, list[str]] = {name: toks for name, toks in parsed_dirs}
    used_script_nonce = False
    used_style_nonce = False
    blocked = False
    block_reason = ""

    def _ensure_asset_allowed(
        *,
        kind: str,
        elem_dir: str,
        src_dir: str,
        exact_url: str,
        exact_url_l: str,
        allow_strict_dynamic: bool,
    ) -> tuple[bool, bool, str]:
        nonlocal parsed_dirs, dir_map
        eff_name = (
            elem_dir if elem_dir in dir_map else (
                src_dir if src_dir in dir_map else (
                    "default-src" if "default-src" in dir_map else ""
                )
            )
        )
        if not eff_name:
            return False, False, ""

        toks = list(dir_map[eff_name])
        toks_l = [t.lower() for t in toks]

        if allow_strict_dynamic and "'strict-dynamic'" in toks_l:
            if not nonce:
                return False, True, f"{eff_name} uses 'strict-dynamic' without nonce"
            nonce_tok = f"'nonce-{nonce}'"
            if eff_name == "default-src":
                new_toks = [t for t in toks if t.lower() != "'none'"]
                new_toks.append(nonce_tok)
                parsed_dirs.append((src_dir, new_toks))
                dir_map[src_dir] = new_toks
            else:
                if nonce_tok.lower() not in toks_l:
                    new_toks = [t for t in toks if t.lower() != "'none'"]
                    new_toks.append(nonce_tok)
                    dir_map[eff_name] = new_toks
                    parsed_dirs = [(n, new_toks if n == eff_name else ts) for n, ts in parsed_dirs]
            return True, False, ""

        # External same-origin asset is already authorized by 'self', '*', or exact URL
        if "'self'" in toks_l or "*" in toks_l or (exact_url_l and exact_url_l in toks_l):
            return False, False, ""

        # Authorizing ONLY the exact virtual asset URL never broadens upstream app scripts/styles
        if exact_url:
            if eff_name == "default-src":
                new_toks = [t for t in toks if t.lower() != "'none'"]
                new_toks.append(exact_url)
                parsed_dirs.append((src_dir, new_toks))
                dir_map[src_dir] = new_toks
            else:
                new_toks = [t for t in toks if t.lower() != "'none'"]
                new_toks.append(exact_url)
                dir_map[eff_name] = new_toks
                parsed_dirs = [(n, new_toks if n == eff_name else ts) for n, ts in parsed_dirs]
            return False, False, ""

        return False, True, f"{eff_name} blocks {kind} without isolated_origin"

    s_nonce, s_blk, s_reason = _ensure_asset_allowed(
        kind="script",
        elem_dir="script-src-elem",
        src_dir="script-src",
        exact_url=js_url,
        exact_url_l=js_url_l,
        allow_strict_dynamic=True,
    )
    if s_nonce:
        used_script_nonce = True
    if s_blk:
        blocked = True
        block_reason = s_reason

    st_nonce, st_blk, st_reason = _ensure_asset_allowed(
        kind="style",
        elem_dir="style-src-elem",
        src_dir="style-src",
        exact_url=css_url,
        exact_url_l=css_url_l,
        allow_strict_dynamic=False,
    )
    if st_nonce:
        used_style_nonce = True
    if st_blk and not blocked:
        blocked = True
        block_reason = st_reason

    out = "; ".join(f"{name} {' '.join(toks)}".strip() for name, toks in parsed_dirs)
    return {
        "policy": out,
        "used_script_nonce": used_script_nonce,
        "used_style_nonce": used_style_nonce,
        "blocked": blocked,
        "reason": block_reason,
    }


def _prepare_csp_for_inspector(
    csp_value: str,
    *,
    isolated_origin: str = "",
    nonce: str = "",
) -> dict[str, Any]:
    """Process one Content-Security-Policy header (which may contain comma-separated policies)."""
    raw_policies = [p.strip() for p in str(csp_value or "").split(",") if p.strip()]
    out_policies: list[str] = []
    used_script_nonce = False
    used_style_nonce = False
    blocked = False
    reason = ""
    for pol in raw_policies:
        res = _prepare_single_csp_policy(pol, isolated_origin=isolated_origin, nonce=nonce)
        if res["policy"]:
            out_policies.append(res["policy"])
        used_script_nonce = used_script_nonce or res["used_script_nonce"]
        used_style_nonce = used_style_nonce or res["used_style_nonce"]
        if res["blocked"] and not blocked:
            blocked = True
            reason = res["reason"]
    return {
        "header": ", ".join(out_policies),
        "used_script_nonce": used_script_nonce,
        "used_style_nonce": used_style_nonce,
        "blocked": blocked,
        "reason": reason,
    }


_REFERRER_POLICY_REWRITE = {
    "no-referrer": "same-origin",
    "never": "same-origin",
    "none": "same-origin",
    "origin": "origin-when-cross-origin",
    "strict-origin": "strict-origin-when-cross-origin",
}

_VALID_REFERRER_POLICIES = frozenset({
    "no-referrer",
    "no-referrer-when-downgrade",
    "origin",
    "origin-when-cross-origin",
    "same-origin",
    "strict-origin",
    "strict-origin-when-cross-origin",
    "unsafe-url",
    "never",
    "none",
    "default",
    "always",
})

_SCRIPT_STYLE_BLOCK_RE = re.compile(
    r"(<script\b[^>]*>)([\s\S]*?)(</script>)|(<style\b[^>]*>)([\s\S]*?)(</style>)",
    re.IGNORECASE,
)
_META_TAG_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_META_NAME_REFERRER_RE = re.compile(
    r"""(?<![A-Za-z0-9_-])name\s*=\s*(?:"referrer"|'referrer'|referrer(?=\s|/|>))""",
    re.IGNORECASE,
)
_META_CONTENT_RE = re.compile(
    r"""((?<![A-Za-z0-9_-])content\s*=\s*)(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""",
    re.IGNORECASE,
)
_TAG_REFERRERPOLICY_RE = re.compile(
    r"""(<(?:img|link|script|iframe|source)\b[^>]*?(?<![A-Za-z0-9_-])referrerpolicy\s*=\s*)(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""",
    re.IGNORECASE,
)


def _sanitize_proxy_referrer_policy(value: str) -> str:
    """
    Fast Preview Proxy routes root-relative subrequests (/styles.css, /app.js, /api/*)
    using the same-origin Referer path (`/api/preview-proxy/<port>/...`).
    Policies that strip same-origin Referer or its path (`no-referrer`, `origin`,
    `strict-origin`) break proxied assets/APIs. Rewrite them to the closest policy
    that keeps full same-origin Referer while preserving cross-origin privacy.
    """
    tokens = [t.strip().lower() for t in (value or "").split(",") if t.strip()]
    effective = ""
    for tok in tokens:
        if tok in _VALID_REFERRER_POLICIES:
            effective = tok
    if not effective:
        return "same-origin"
    return _REFERRER_POLICY_REWRITE.get(effective, effective)


def _replace_policy_attr_match(m: re.Match[str]) -> str:
    prefix = m.group(1)
    if m.group(2) is not None:
        raw_val, quote = m.group(2), '"'
    elif m.group(3) is not None:
        raw_val, quote = m.group(3), "'"
    else:
        raw_val, quote = m.group(4) or "", ""
    sanitized = _sanitize_proxy_referrer_policy(raw_val)
    if sanitized == raw_val.strip().lower():
        return m.group(0)
    return f"{prefix}{quote}{sanitized}{quote}"


def _rewrite_html_chunk_referrer_policy(chunk: str) -> str:
    def _rewrite_meta(m: re.Match[str]) -> str:
        tag = m.group(0)
        if not _META_NAME_REFERRER_RE.search(tag):
            return tag
        return _META_CONTENT_RE.sub(_replace_policy_attr_match, tag, count=1)

    chunk = _META_TAG_RE.sub(_rewrite_meta, chunk)
    return _TAG_REFERRERPOLICY_RE.sub(_replace_policy_attr_match, chunk)


def _rewrite_html_referrer_policy(html_bytes: bytes) -> bytes:
    if b"referrer" not in html_bytes.lower():
        return html_bytes
    text = html_bytes.decode("utf-8", errors="surrogateescape")
    parts: list[str] = []
    pos = 0
    for m in _SCRIPT_STYLE_BLOCK_RE.finditer(text):
        if m.start() > pos:
            parts.append(_rewrite_html_chunk_referrer_policy(text[pos:m.start()]))
        if m.group(1) is not None:
            open_tag = _TAG_REFERRERPOLICY_RE.sub(_replace_policy_attr_match, m.group(1))
            parts.append(open_tag + m.group(2) + m.group(3))
        else:
            parts.append(m.group(0))
        pos = m.end()
    if pos < len(text):
        parts.append(_rewrite_html_chunk_referrer_policy(text[pos:]))
    return "".join(parts).encode("utf-8", errors="surrogateescape")


_META_HTTP_EQUIV_CSP_RE = re.compile(
    r"""(?<![A-Za-z0-9_-])http-equiv\s*=\s*(?:"content-security-policy"|'content-security-policy'|content-security-policy(?=\s|/|>))""",
    re.IGNORECASE,
)


def _rewrite_html_meta_csp(
    html_bytes: bytes,
    *,
    isolated_origin: str = "",
    nonce: str = "",
) -> tuple[bytes, bool, bool, bool, str]:
    """Rewrite any <meta http-equiv="Content-Security-Policy"> outside <script>/<style> blocks."""
    if b"content-security-policy" not in html_bytes.lower():
        return html_bytes, False, False, False, ""
    text = html_bytes.decode("utf-8", errors="surrogateescape")
    used_script_nonce = False
    used_style_nonce = False
    blocked = False
    reason = ""

    def _rewrite_chunk(chunk: str) -> str:
        def _rewrite_meta(m: re.Match[str]) -> str:
            nonlocal used_script_nonce, used_style_nonce, blocked, reason
            tag = m.group(0)
            if not _META_HTTP_EQUIV_CSP_RE.search(tag):
                return tag

            def _repl_content(cm: re.Match[str]) -> str:
                nonlocal used_script_nonce, used_style_nonce, blocked, reason
                prefix = cm.group(1)
                if cm.group(2) is not None:
                    raw_val, quote = cm.group(2), '"'
                elif cm.group(3) is not None:
                    raw_val, quote = cm.group(3), "'"
                else:
                    raw_val, quote = cm.group(4) or "", '"'
                decoded = html.unescape(raw_val)
                res = _prepare_csp_for_inspector(decoded, isolated_origin=isolated_origin, nonce=nonce)
                used_script_nonce = used_script_nonce or res["used_script_nonce"]
                used_style_nonce = used_style_nonce or res["used_style_nonce"]
                if res["blocked"] and not blocked:
                    blocked = True
                    reason = res["reason"]
                rewritten = html.escape(res["header"], quote=True)
                if quote == "'":
                    rewritten = rewritten.replace("'", "&#39;")
                return f"{prefix}{quote}{rewritten}{quote}"

            return _META_CONTENT_RE.sub(_repl_content, tag, count=1)

        return _META_TAG_RE.sub(_rewrite_meta, chunk)

    parts: list[str] = []
    pos = 0
    for m in _SCRIPT_STYLE_BLOCK_RE.finditer(text):
        if m.start() > pos:
            parts.append(_rewrite_chunk(text[pos:m.start()]))
        parts.append(m.group(0))
        pos = m.end()
    if pos < len(text):
        parts.append(_rewrite_chunk(text[pos:]))
    return "".join(parts).encode("utf-8", errors="surrogateescape"), used_script_nonce, used_style_nonce, blocked, reason


def _inject_inspector_into_html(
    html_bytes: bytes,
    proxy_port: int,
    *,
    dashboard_origin: str = "",
    isolated_origin: str = "",
    script_nonce: str = "",
    style_nonce: str = "",
) -> bytes:
    css_tag_s, js_tag_s = build_inspector_asset_tags(
        proxy_port,
        f"http://127.0.0.1:{proxy_port}",
        dashboard_origin=dashboard_origin,
        isolated_origin=isolated_origin,
        script_nonce=script_nonce,
        style_nonce=style_nonce,
    )
    css_tag = css_tag_s.encode("utf-8")
    js_tag = js_tag_s.encode("utf-8")

    out = html_bytes
    lower = out.lower()
    idx_head = lower.rfind(b"</head>")
    if idx_head != -1:
        out = out[:idx_head] + css_tag + out[idx_head:]
    else:
        idx_body_early = lower.rfind(b"</body>")
        if idx_body_early != -1:
            out = out[:idx_body_early] + css_tag + out[idx_body_early:]
        else:
            out = css_tag + out

    lower2 = out.lower()
    idx_body = lower2.rfind(b"</body>")
    if idx_body != -1:
        return out[:idx_body] + js_tag + out[idx_body:]
    idx_html = lower2.rfind(b"</html>")
    if idx_html != -1:
        return out[:idx_html] + js_tag + out[idx_html:]
    return out + js_tag


def _rewrite_proxy_location(loc: str, port: int, *, isolated_origin: str = "") -> str:
    if not loc:
        return loc
    if isolated_origin:
        if loc.startswith("/"):
            return loc
        try:
            u = urlparse(loc)
            if u.scheme in ("http", "https") and u.hostname in ("127.0.0.1", "localhost") and (u.port == port):
                rest = u.path or "/"
                if u.query:
                    rest += "?" + u.query
                if u.fragment:
                    rest += "#" + u.fragment
                return rest
        except Exception:
            pass
        return loc
    prefix = f"/api/preview-proxy/{port}"
    if loc.startswith(prefix):
        return loc
    if loc.startswith("/"):
        return prefix + loc
    try:
        u = urlparse(loc)
        if u.scheme in ("http", "https") and u.hostname in ("127.0.0.1", "localhost") and (u.port == port):
            rest = u.path or "/"
            if u.query:
                rest += "?" + u.query
            if u.fragment:
                rest += "#" + u.fragment
            return prefix + rest
    except Exception:
        pass
    return loc


def _sanitize_preview_request_cookies(raw_cookie: str) -> str:
    """Strip SoftwareFactory dashboard/preview auth cookies before forwarding to local dev app."""
    kept: list[str] = []
    for part in str(raw_cookie or "").split(";"):
        seg = part.strip()
        if not seg or "=" not in seg:
            continue
        name = seg.split("=", 1)[0].strip().lower()
        if name in ("sf_session", PREVIEW_COOKIE_NAME.lower()):
            continue
        kept.append(seg)
    return "; ".join(kept)


def _sanitize_preview_set_cookie(raw_set_cookie: str) -> str | None:
    """Allow previewed app cookies on the isolated preview origin while stripping Domain and protecting SF cookies."""
    val = str(raw_set_cookie or "").strip()
    if not val or "=" not in val:
        return None
    name = val.split("=", 1)[0].strip().lower()
    if name in ("sf_session", PREVIEW_COOKIE_NAME.lower()):
        return None
    parts = [p.strip() for p in val.split(";") if p.strip()]
    cleaned = [parts[0]]
    for attr in parts[1:]:
        if attr.lower().startswith("domain="):
            continue
        cleaned.append(attr)
    return "; ".join(cleaned)


def proxy_local_http(
    port: int,
    method: str,
    target_path: str,
    req_headers: dict[str, str],
    req_body: bytes | None = None,
    *,
    inject_inspector: bool = True,
    timeout: float = 15.0,
    dashboard_origin: str = "",
    isolated_origin: str = "",
) -> tuple[int, list[tuple[str, str]], bytes]:
    """
    Forward an HTTP request strictly to 127.0.0.1:<port>.
    Returns (status_code, response_headers, response_body).
    """
    valid_port = validate_local_port(port)
    clean_method = (method or "GET").upper()
    if clean_method not in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
        raise ValueError(f"Unsupported HTTP method: {clean_method}")

    path = target_path if target_path.startswith("/") else "/" + target_path
    out_headers: dict[str, str] = {
        "Host": f"127.0.0.1:{valid_port}",
        "Accept-Encoding": "identity",
        "X-SF-Preview-Proxy": "1",
    }
    for k, v in req_headers.items():
        kl = k.lower()
        if kl == "cookie" and isolated_origin:
            cleaned_ck = _sanitize_preview_request_cookies(v)
            if cleaned_ck:
                out_headers["Cookie"] = cleaned_ck
            continue
        if (
            kl in HOP_BY_HOP_HEADERS
            or kl in (
                "host", "accept-encoding", "content-length", "cookie", "origin", "referer",
                "authorization", "x-api-key",
                "x-sf-requested-with", "x-forwarded-for", "x-forwarded-proto", "x-forwarded-host",
            )
            or kl.startswith("proxy-")
            or kl.startswith("cf-")
        ):
            continue
        out_headers[k] = v

    if req_body is not None:
        out_headers["Content-Length"] = str(len(req_body))

    conn = http.client.HTTPConnection("127.0.0.1", valid_port, timeout=timeout)
    try:
        conn.request(clean_method, path, body=req_body, headers=out_headers)
        resp = conn.getresponse()
        raw_body = b"" if clean_method == "HEAD" else resp.read(16 * 1024 * 1024)
        status = resp.status
        raw_headers = resp.getheaders()
    except (OSError, http.client.HTTPException) as exc:
        err_html = (
            "<!DOCTYPE html><html><head><meta charset='utf-8'><style>"
            "body{font-family:-apple-system,sans-serif;background:#181818;color:#d4d4d4;"
            "display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:24px}"
            ".card{max-width:480px;background:#222;border:1px solid #333;border-radius:10px;padding:20px 24px}"
            "h3{margin:0 0 8px;color:#fff;font-size:15px}p{margin:6px 0;font-size:13px;color:#aaa;line-height:1.5}"
            "code{background:#111;padding:2px 6px;border-radius:4px;color:#79c0ff}"
            "</style></head><body><div class='card'>"
            f"<h3>Không thể kết nối tới <code>127.0.0.1:{valid_port}</code></h3>"
            f"<p>{html.escape(str(exc))}</p>"
            "<p>Hãy chắc chắn dev server đang chạy trên cổng này (ví dụ mở Terminal bên dưới chạy <code>npm run dev</code>), rồi bấm Reload.</p>"
            "</div></body></html>"
        ).encode("utf-8")
        record_preview_bridge_status(
            valid_port,
            status="upstream_error",
            reason=str(exc),
            content_type="text/html",
            http_status=502,
            path=path,
        )
        return 502, [("Content-Type", "text/html; charset=utf-8"), ("Cache-Control", "no-store")], err_html
    finally:
        try:
            conn.close()
        except Exception:
            pass

    ctype = ""
    content_encoding = ""
    out_resp_headers: list[tuple[str, str]] = []
    upstream_csp_headers: list[tuple[str, str]] = []
    for k, v in raw_headers:
        kl = k.lower()
        if kl == "content-encoding":
            content_encoding = v.strip().lower()
            continue
        if kl in HOP_BY_HOP_HEADERS or kl in STRIP_FRAME_HEADERS or kl == "content-length":
            continue
        if kl == "content-security-policy":
            upstream_csp_headers.append((k, v))
            continue
        if kl == "referrer-policy":
            out_resp_headers.append((k, _sanitize_proxy_referrer_policy(v)))
            continue
        if kl == "location" and status in (301, 302, 303, 307, 308):
            out_resp_headers.append((k, _rewrite_proxy_location(v, valid_port, isolated_origin=isolated_origin)))
            continue
        if kl == "set-cookie":
            if isolated_origin:
                safe_sc = _sanitize_preview_set_cookie(v)
                if safe_sc:
                    out_resp_headers.append(("Set-Cookie", safe_sc))
            continue
        if kl == "content-type":
            ctype = v.lower()
        out_resp_headers.append((k, v))

    clean_dash = _normalize_origin(dashboard_origin)
    is_html_doc = (clean_method != "HEAD" and "text/html" in ctype)
    per_resp_nonce = base64.b64encode(secrets.token_bytes(16)).decode("ascii") if (is_html_doc and inject_inspector) else ""
    used_script_nonce = False
    used_style_nonce = False
    csp_blocked = False
    csp_block_reason = ""

    for k, v in upstream_csp_headers:
        if is_html_doc and inject_inspector:
            csp_res = _prepare_csp_for_inspector(v, isolated_origin=isolated_origin, nonce=per_resp_nonce)
            if csp_res["header"]:
                out_resp_headers.append((k, csp_res["header"]))
            used_script_nonce = used_script_nonce or csp_res["used_script_nonce"]
            used_style_nonce = used_style_nonce or csp_res["used_style_nonce"]
            if csp_res["blocked"] and not csp_blocked:
                csp_blocked = True
                csp_block_reason = csp_res["reason"]
        else:
            cleaned_csp = _strip_csp_frame_ancestors(v)
            if cleaned_csp:
                out_resp_headers.append((k, cleaned_csp))

    if clean_dash:
        out_resp_headers.append(("Content-Security-Policy", f"frame-ancestors {clean_dash}"))

    if raw_body and clean_method != "HEAD" and content_encoding:
        if "gzip" in content_encoding:
            try:
                raw_body = gzip.decompress(raw_body)
            except Exception:
                pass
        elif "deflate" in content_encoding:
            try:
                raw_body = zlib.decompress(raw_body)
            except zlib.error:
                try:
                    raw_body = zlib.decompress(raw_body, -zlib.MAX_WBITS)
                except Exception:
                    pass

    final_body = raw_body
    if is_html_doc:
        final_body = _rewrite_html_referrer_policy(raw_body)
        if inject_inspector:
            final_body, meta_sn, meta_stn, meta_blk, meta_reason = _rewrite_html_meta_csp(
                final_body,
                isolated_origin=isolated_origin,
                nonce=per_resp_nonce,
            )
            used_script_nonce = used_script_nonce or meta_sn
            used_style_nonce = used_style_nonce or meta_stn
            if meta_blk and not csp_blocked:
                csp_blocked = True
                csp_block_reason = meta_reason

            if not _normalize_origin(isolated_origin):
                record_preview_bridge_status(
                    valid_port,
                    status="csp_blocked",
                    reason="Isolated preview origin required for safe external inspector injection",
                    content_type=ctype,
                    http_status=status,
                    path=path,
                )
            elif csp_blocked:
                record_preview_bridge_status(
                    valid_port,
                    status="csp_blocked",
                    reason=csp_block_reason or "Upstream CSP blocks preview inspector",
                    content_type=ctype,
                    http_status=status,
                    path=path,
                )
            else:
                final_body = _inject_inspector_into_html(
                    final_body,
                    valid_port,
                    dashboard_origin=clean_dash,
                    isolated_origin=isolated_origin,
                    script_nonce=per_resp_nonce if used_script_nonce else "",
                    style_nonce=per_resp_nonce if used_style_nonce else "",
                )
                out_resp_headers.append(("Cache-Control", "no-store"))
                record_preview_bridge_status(
                    valid_port,
                    status="injected",
                    reason="",
                    content_type=ctype,
                    http_status=status,
                    path=path,
                )
    elif clean_method == "GET" and inject_inspector and status < 300:
        # Track non-HTML document navigations only when request Accept prefers HTML
        req_accept = ""
        for rk, rv in req_headers.items():
            if rk.lower() == "accept":
                req_accept = str(rv or "").lower()
                break
        if "text/html" in req_accept:
            record_preview_bridge_status(
                valid_port,
                status="non_html",
                reason=f"Document returned {ctype or 'unknown content-type'} instead of text/html",
                content_type=ctype,
                http_status=status,
                path=path,
            )

    return status, out_resp_headers, final_body


# ── Minimal Pure-Stdlib RFC 6455 WebSocket Client (for Chrome DevTools Protocol) ──

_MAX_WS_FRAME_BYTES = 64 * 1024 * 1024


class _SimpleWSClient:
    """Thread-safe minimal RFC 6455 client for local Chrome CDP JSON-RPC over loopback."""

    def __init__(self, ws_url: str, timeout: float = 10.0):
        u = urlparse(ws_url)
        if u.scheme != "ws" or u.hostname not in ("127.0.0.1", "localhost"):
            raise ValueError(f"Only loopback ws:// URLs are allowed (got {ws_url})")
        self.host = "127.0.0.1"
        self.port = u.port or 80
        self.path = u.path + (f"?{u.query}" if u.query else "")
        self._sock = socket.create_connection((self.host, self.port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._send_lock = threading.Lock()
        self._closed = False
        try:
            self._handshake()
            self._sock.settimeout(None)
        except Exception:
            self.close()
            raise

    def _handshake(self) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        req = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        ).encode("ascii")
        self._sock.sendall(req)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket handshake closed unexpectedly")
            buf += chunk
            if len(buf) > 65536:
                raise ConnectionError("WebSocket handshake header too large")
        head, leftover = buf.split(b"\r\n\r\n", 1)
        lines = head.split(b"\r\n")
        status_line = lines[0].decode("latin1", errors="ignore")
        if " 101 " not in status_line:
            raise ConnectionError(f"WebSocket handshake rejected: {status_line}")
        accept_hdr = ""
        for hline in lines[1:]:
            if b":" in hline:
                hk, hv = hline.split(b":", 1)
                if hk.strip().lower() == b"sec-websocket-accept":
                    accept_hdr = hv.strip().decode("latin1", errors="ignore")
                    break
        if accept_hdr != expected_accept:
            raise ConnectionError("WebSocket handshake Sec-WebSocket-Accept mismatch")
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
        header = bytearray()
        header.append(0x80 | (opcode & 0x0F))
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = _xor_mask_fast(payload, mask)
        with self._send_lock:
            if self._closed:
                raise ConnectionError("WebSocket already closed")
            self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self) -> str | None:
        chunks: list[bytes] = []
        total_bytes = 0
        expect_continuation = False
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
                raise ConnectionError(f"WebSocket frame too large ({length} bytes)")
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if masked:
                payload = _xor_mask_fast(payload, mask_key)

            if opcode == 0x8:  # Close
                self.close()
                return None
            if opcode == 0x9:  # Ping -> Pong
                try:
                    self._send_frame(0xA, payload)
                except Exception:
                    pass
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode not in (0x0, 0x1):
                self.close()
                raise ConnectionError(f"Unsupported WebSocket opcode: 0x{opcode:x}")
            if expect_continuation and opcode != 0x0:
                self.close()
                raise ConnectionError("Expected WebSocket continuation frame")
            if not expect_continuation and opcode == 0x0:
                self.close()
                raise ConnectionError("Unexpected WebSocket continuation frame")
            total_bytes += len(payload)
            if total_bytes > _MAX_WS_FRAME_BYTES:
                self.close()
                raise ConnectionError("WebSocket fragmented message exceeds 64 MiB limit")
            chunks.append(payload)
            if fin:
                return b"".join(chunks).decode("utf-8", errors="replace")
            expect_continuation = True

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


class _CDPConnection:
    """Thread-safe JSON-RPC wrapper around _SimpleWSClient with event dispatching."""

    def __init__(self, ws_url: str, on_event=None):
        self._ws = _SimpleWSClient(ws_url)
        self._on_event = on_event
        self._lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self._alive = True
        self._reader = threading.Thread(target=self._read_loop, daemon=True, name="CDPReader")
        self._reader.start()

    def _read_loop(self) -> None:
        try:
            while self._alive:
                raw = self._ws.recv_text()
                if raw is None:
                    break
                try:
                    msg = json.loads(raw)
                except Exception:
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
            try:
                self._ws.close()
            except Exception:
                pass

    def send_async(self, method: str, params: dict[str, Any] | None = None) -> None:
        """Fire-and-forget CDP command (used for screencast ACK & low-latency input events)."""
        with self._lock:
            if not self._alive:
                return
            mid = self._next_id
            self._next_id += 1
        payload: dict[str, Any] = {"id": mid, "method": method}
        if params is not None:
            payload["params"] = params
        try:
            self._ws.send_text(json.dumps(payload))
        except Exception:
            pass

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 12.0) -> dict[str, Any]:
        ev = threading.Event()
        box: dict[str, Any] = {}
        with self._lock:
            if not self._alive:
                raise RuntimeError("CDP connection is closed")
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


# ── Real Chrome CDP Session Manager (Max 1 Session, WD_BLACK-only) ─────────────

ALLOWED_URL_SCHEMES = ("http", "https", "chrome-extension", "about")


def validate_preview_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url:
        return "about:blank"
    if url.startswith("-"):
        raise ValueError("Invalid preview URL: leading '-' is not allowed")
    if re.match(r"^:\d{1,5}(?:/.*)?$", url):
        url = f"http://127.0.0.1{url}"
    elif re.match(r"^(?:localhost|127\.0\.0\.1)(?::\d{1,5})?(?:/.*)?$", url, flags=re.IGNORECASE):
        url = f"http://{url}"
    elif not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", url):
        url = f"https://{url}"
    u = urlparse(url)
    scheme = u.scheme.lower()
    if scheme not in ALLOWED_URL_SCHEMES:
        raise ValueError(f"Unsupported URL scheme: {u.scheme}")
    if scheme in ("http", "https"):
        host = (u.hostname or "").strip().lower().rstrip(".")
        if host in ssrf_policy.BLOCKED_METADATA_HOSTS:
            raise ValueError(f"Preview URL cannot target cloud metadata host: {host}")
        if host in ("127.0.0.1", "localhost", "::1") and u.port:
            if int(u.port) in _get_blocked_local_ports():
                raise ValueError(f"Preview URL port {u.port} is reserved and blocked")
    return url


def find_chrome_binary() -> str | None:
    override = os.environ.get("SF_CHROME_BIN", "").strip()
    if override and Path(override).is_file():
        return override
    for cand in CHROME_CANDIDATES:
        if Path(cand).is_file():
            return cand
    return None


def _ensure_wd_black_temp_dir() -> Path:
    """Enforce GEMINI.md strict WD_BLACK-only storage policy — NEVER fall back to /Users/sever."""
    if not WD_BLACK_SYSTEM.is_dir():
        raise RuntimeError(
            "WD_BLACK is not mounted (/Volumes/WD_BLACK/System missing). "
            "Refusing to launch Chrome on internal SSD."
        )
    WD_BLACK_PROFILES.mkdir(parents=True, exist_ok=True)
    prof_dir = WD_BLACK_PROFILES / f"sf-preview-chrome-{uuid.uuid4().hex}"
    prof_dir.mkdir(mode=0o700)
    return prof_dir


def _ensure_wd_black_profile_dir(persistent_key: str = "") -> tuple[Path, bool]:
    """Return (profile_dir, is_persistent). Always confined to /Volumes/WD_BLACK."""
    clean_key = re.sub(r"[^A-Za-z0-9_-]+", "-", (persistent_key or "").strip()).strip("-")[:48]
    if clean_key:
        if not WD_BLACK_SYSTEM.is_dir():
            raise RuntimeError(
                "WD_BLACK is not mounted (/Volumes/WD_BLACK/System missing). "
                "Refusing to launch Chrome on internal SSD."
            )
        WD_BLACK_PROFILES.mkdir(parents=True, exist_ok=True)
        prof_dir = WD_BLACK_PROFILES / f"sf-preview-{clean_key}"
        if prof_dir.is_symlink():
            raise RuntimeError("Refusing a symlinked preview profile")
        prof_dir.mkdir(mode=0o700, exist_ok=True)
        prof_dir.chmod(0o700)
        return prof_dir, True
    return _ensure_wd_black_temp_dir(), False


def _dispatch_cdp_input(
    cdp: _CDPConnection,
    payload: dict[str, Any],
    default_w: int,
    default_h: int,
) -> None:
    """Forward mouse (click, drag-select, hover, right-click), wheel, and keyboard events via CDP."""
    kind = str(payload.get("kind") or "")
    modifiers = int(payload.get("modifiers") or 0)

    if kind == "click":
        x = float(payload.get("x") or 0)
        y = float(payload.get("y") or 0)
        btn = str(payload.get("button") or "left")
        clicks = int(payload.get("clickCount") or 1)
        cdp.send_async("Input.dispatchMouseEvent", {
            "type": "mouseMoved", "x": x, "y": y, "modifiers": modifiers,
        })
        cdp.send_async("Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": x, "y": y, "button": btn,
            "clickCount": clicks, "modifiers": modifiers,
        })
        cdp.call("Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": x, "y": y, "button": btn,
            "clickCount": clicks, "modifiers": modifiers,
        }, timeout=4.0)
    elif kind == "mousedown":
        x = float(payload.get("x") or 0)
        y = float(payload.get("y") or 0)
        btn = str(payload.get("button") or "left")
        clicks = int(payload.get("clickCount") or 1)
        buttons = int(payload.get("buttons") if payload.get("buttons") is not None else (2 if btn == "right" else 1))
        cdp.send_async("Input.dispatchMouseEvent", {
            "type": "mouseMoved", "x": x, "y": y, "modifiers": modifiers,
        })
        cdp.call("Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": x, "y": y, "button": btn,
            "buttons": buttons, "clickCount": clicks, "modifiers": modifiers,
        }, timeout=4.0)
    elif kind in ("mousemove", "move"):
        x = float(payload.get("x") or 0)
        y = float(payload.get("y") or 0)
        buttons = int(payload.get("buttons") or 0)
        ev: dict[str, Any] = {
            "type": "mouseMoved", "x": x, "y": y, "buttons": buttons, "modifiers": modifiers,
        }
        if buttons & 1:
            ev["button"] = "left"
        elif buttons & 2:
            ev["button"] = "right"
        cdp.send_async("Input.dispatchMouseEvent", ev)
    elif kind == "mouseup":
        x = float(payload.get("x") or 0)
        y = float(payload.get("y") or 0)
        btn = str(payload.get("button") or "left")
        clicks = int(payload.get("clickCount") or 1)
        cdp.call("Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": x, "y": y, "button": btn,
            "buttons": 0, "clickCount": clicks, "modifiers": modifiers,
        }, timeout=4.0)
    elif kind == "contextmenu":
        x = float(payload.get("x") or 0)
        y = float(payload.get("y") or 0)
        cdp.send_async("Input.dispatchMouseEvent", {
            "type": "mouseMoved", "x": x, "y": y, "modifiers": modifiers,
        })
        cdp.send_async("Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": x, "y": y, "button": "right",
            "buttons": 2, "clickCount": 1, "modifiers": modifiers,
        })
        cdp.call("Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": x, "y": y, "button": "right",
            "buttons": 0, "clickCount": 1, "modifiers": modifiers,
        }, timeout=4.0)
    elif kind == "wheel":
        x = float(payload.get("x") or default_w / 2)
        y = float(payload.get("y") or default_h / 2)
        dx = float(payload.get("deltaX") or 0)
        dy = float(payload.get("deltaY") or 0)
        cdp.send_async("Input.dispatchMouseEvent", {
            "type": "mouseWheel", "x": x, "y": y, "deltaX": dx, "deltaY": dy, "modifiers": modifiers,
        })
    elif kind == "text":
        text = str(payload.get("text") or "")
        if text:
            cdp.send_async("Input.insertText", {"text": text})
    elif kind == "key":
        key = str(payload.get("key") or "")
        code = str(payload.get("code") or "")
        vk = int(payload.get("keyCode") or 0)
        cdp.send_async("Input.dispatchKeyEvent", {
            "type": "rawKeyDown",
            "key": key,
            "code": code,
            "windowsVirtualKeyCode": vk,
            "nativeVirtualKeyCode": vk,
            "modifiers": modifiers,
        })
        if len(key) == 1 and not (modifiers & (1 | 2 | 4)):
            cdp.send_async("Input.dispatchKeyEvent", {
                "type": "char", "text": key, "modifiers": modifiers,
            })
        cdp.send_async("Input.dispatchKeyEvent", {
            "type": "keyUp",
            "key": key,
            "code": code,
            "windowsVirtualKeyCode": vk,
            "nativeVirtualKeyCode": vk,
            "modifiers": modifiers,
        })


class _ExtViewPanel:
    """Live interactive CDP controller for a docked Extension Side Panel / Popup / Options target."""

    def __init__(
        self,
        *,
        debug_port: int,
        target_id: str,
        url: str,
        extension_id: str,
        extension_name: str,
        kind: str = "sidepanel",
        width: int = 380,
        height: int = 720,
        created_by_us: bool = False,
        on_console_error: Any = None,
        browser_cdp: _CDPConnection | None = None,
    ):
        self.view_id = f"ev_{uuid.uuid4().hex[:10]}"
        self.target_id = target_id
        self.url = url
        self.title = extension_name or "Extension"
        self.extension_id = extension_id
        self.extension_name = extension_name
        self.kind = kind
        self.width = max(260, min(960, int(width)))
        self.height = max(260, min(1440, int(height)))
        self.created_by_us = created_by_us
        self._on_console_error = on_console_error
        self._lock = threading.Lock()
        self._frame_cond = threading.Condition()
        self._frame_seq = 0
        self._latest_frame: bytes = b""
        self._closed = False
        self._cdp: _CDPConnection | None = None
        self._browser_cdp: _CDPConnection | None = browser_cdp
        self._target_closed = False

        ws_url = f"ws://127.0.0.1:{debug_port}/devtools/page/{target_id}"
        try:
            self._cdp = _CDPConnection(ws_url, on_event=self._handle_cdp_event)
            self._cdp.call("Page.enable", timeout=5.0)
            self._cdp.call("Runtime.enable", timeout=5.0)
            self._cdp.call("Log.enable", timeout=5.0)
            if kind == "sidepanel" and not created_by_us:
                # Let Chrome's native side-panel layout animation settle before locking metrics
                time.sleep(0.32)
            self._apply_viewport_locked()
            self._start_screencast_locked()
        except Exception:
            self.close(browser_cdp)
            raise

    def _handle_cdp_event(self, method: str, params: dict[str, Any]) -> None:
        if method == "Page.screencastFrame":
            sid = params.get("sessionId")
            data_b64 = params.get("data") or ""
            if sid is not None and self._cdp and self._cdp._alive:
                self._cdp.send_async("Page.screencastFrameAck", {"sessionId": sid})
            if data_b64:
                try:
                    raw = base64.b64decode(data_b64)
                except Exception:
                    return
                with self._frame_cond:
                    self._latest_frame = raw
                    self._frame_seq += 1
                    self._frame_cond.notify_all()
        elif method == "Page.frameNavigated":
            frame = params.get("frame") or {}
            if not frame.get("parentId") and frame.get("url"):
                self.url = str(frame["url"])
        elif method == "Runtime.consoleAPICalled":
            ctype = str(params.get("type") or "")
            if ctype in ("error", "assert") and callable(self._on_console_error):
                args = params.get("args") or []
                parts = [str(a["value"]) if "value" in a else str(a.get("description") or "") for a in args[:6]]
                msg = f"[Ext: {self.extension_name}] " + (" ".join(parts).strip()[:520] or "console.error")
                self._on_console_error(msg, self.url)
        elif method == "Runtime.exceptionThrown" and callable(self._on_console_error):
            det = params.get("exceptionDetails") or {}
            exc_obj = det.get("exception") or {}
            msg = f"[Ext: {self.extension_name}] " + str(exc_obj.get("description") or det.get("text") or "Uncaught Exception")[:520]
            self._on_console_error(msg, str(det.get("url") or self.url))

    def _apply_viewport_locked(self) -> None:
        if not self._cdp or not self._cdp._alive:
            return
        try:
            self._cdp.call("Emulation.clearDeviceMetricsOverride", timeout=3.0)
            time.sleep(0.06)
        except Exception:
            pass
        self._cdp.call("Emulation.setDeviceMetricsOverride", {
            "width": self.width,
            "height": self.height,
            "deviceScaleFactor": 1,
            "mobile": False,
            "screenWidth": self.width,
            "screenHeight": self.height,
        }, timeout=4.0)

    def _start_screencast_locked(self) -> None:
        if not self._cdp or not self._cdp._alive:
            return
        try:
            self._cdp.call("Page.startScreencast", {
                "format": "jpeg",
                "quality": 72,
                "maxWidth": self.width,
                "maxHeight": self.height,
                "everyNthFrame": 1,
            }, timeout=5.0)
        except Exception:
            pass

    def is_alive(self) -> bool:
        return not self._closed and self._cdp is not None and self._cdp._alive

    def status_dict(self) -> dict[str, Any]:
        return {
            "view_id": self.view_id,
            "target_id": self.target_id,
            "extension_id": self.extension_id,
            "extension_name": self.extension_name,
            "kind": self.kind,
            "url": self.url,
            "title": self.title,
            "width": self.width,
            "height": self.height,
            "alive": self.is_alive(),
        }

    def set_viewport(self, width: int, height: int) -> dict[str, Any]:
        with self._lock:
            self.width = max(260, min(960, int(width)))
            self.height = max(260, min(1440, int(height)))
            if self.is_alive():
                try:
                    self._cdp.call("Page.stopScreencast", timeout=3.0)
                except Exception:
                    pass
                self._apply_viewport_locked()
                self._start_screencast_locked()
        return self.status_dict()

    def reload(self) -> dict[str, Any]:
        if not self.is_alive():
            raise RuntimeError("Extension view closed")
        self._cdp.call("Page.reload", {"ignoreCache": False}, timeout=5.0)
        return self.status_dict()

    def dispatch_input(self, payload: dict[str, Any]) -> None:
        if not self.is_alive():
            raise RuntimeError("Extension view closed")
        _dispatch_cdp_input(self._cdp, payload, self.width, self.height)

    def wait_for_frame(self, last_seq: int, timeout: float = 15.0) -> tuple[int, bytes]:
        with self._frame_cond:
            if self._frame_seq > last_seq and self._latest_frame:
                return self._frame_seq, self._latest_frame
            if last_seq == 0 and not self._latest_frame and self.is_alive():
                self._frame_cond.wait(timeout=0.45)
                if self._frame_seq > 0 and self._latest_frame:
                    return self._frame_seq, self._latest_frame

        if last_seq == 0 and not self._latest_frame and self.is_alive():
            try:
                res = self._cdp.call("Page.captureScreenshot", {"format": "jpeg", "quality": 72}, timeout=6.0)
                raw = base64.b64decode(res.get("data") or "")
                if raw:
                    with self._frame_cond:
                        if not self._latest_frame:
                            self._latest_frame = raw
                            self._frame_seq += 1
                        return self._frame_seq, self._latest_frame
            except Exception:
                pass

        with self._frame_cond:
            if self._frame_seq <= last_seq and self.is_alive():
                self._frame_cond.wait(timeout=timeout)
            return self._frame_seq, self._latest_frame

    def close(self, browser_cdp: _CDPConnection | None = None) -> None:
        close_cdp = browser_cdp or self._browser_cdp
        should_close_target = False
        with self._frame_cond:
            self._closed = True
            self._frame_cond.notify_all()
            if self.created_by_us and not self._target_closed and close_cdp and close_cdp._alive:
                self._target_closed = True
                should_close_target = True
        try:
            if self._cdp:
                self._cdp.close()
        except Exception:
            pass
        if should_close_target:
            try:
                close_cdp.call("Target.closeTarget", {"targetId": self.target_id}, timeout=2.5)
            except Exception:
                pass


class CDPSessionBusyError(RuntimeError):
    """Raised when a CDP preview session is already active and caller did not confirm takeover."""

    def __init__(self, message: str, active_session: dict[str, Any]) -> None:
        super().__init__(message)
        self.active_session = active_session


class CDPBrowserSession:
    def __init__(
        self,
        *,
        url: str,
        width: int = 1280,
        height: int = 800,
        extension_dir: Path | None = None,
        extension_meta: dict[str, Any] | None = None,
        extension_dirs: list[tuple[Path, dict[str, Any]]] | None = None,
        persistent_profile_key: str = "",
        owner_id: str = "",
        task_label: str = "",
    ):
        self.session_id = f"cdp_{uuid.uuid4().hex[:10]}"
        self.owner_id = str(owner_id or "default")
        self.task_label = str(task_label or "")
        self.width = max(320, min(1920, int(width)))
        self.height = max(240, min(1440, int(height)))
        self.current_url = validate_preview_url(url)
        self.title = ""
        self.console_errors: list[dict[str, Any]] = []
        self._console_lock = threading.Lock()
        self.loaded_extensions: list[dict[str, Any]] = []
        self.extension_id = ""
        self.extension_name = (extension_meta or {}).get("name", "")
        self.extension_popup_url = ""
        self.extension_warning = ""
        self._ext_view: _ExtViewPanel | None = None
        self.main_page_target_id = ""
        self.debug_port: int | None = None
        self.last_activity = time.monotonic()
        self._lock = threading.RLock()
        self._title_refresh_lock = threading.Lock()
        self._title_refresh_running = False
        self._title_refresh_pending = False
        self._frame_cond = threading.Condition()
        self._frame_seq = 0
        self._latest_frame: bytes = b""
        self._last_png: bytes = b""
        self._closed = False
        self._stderr_fh: Any = None
        self._stderr_path: Path | None = None

        chrome_bin = find_chrome_binary()
        if not chrome_bin:
            raise RuntimeError("Google Chrome / Chromium binary not found on host.")

        self.profile_dir, self.is_persistent_profile = _ensure_wd_black_profile_dir(persistent_profile_key)
        chrome_env = {
            k: v for k, v in os.environ.items()
            if not k.startswith("SF_DASHBOARD_")
        }
        if WD_BLACK_TEMP.is_dir():
            chrome_env["TMPDIR"] = str(WD_BLACK_TEMP)

        cache_dir = self.profile_dir / "Cache"
        init_win_w = min(3840, max(1280, self.width) + 560)
        init_win_h = min(2400, max(800, self.height) + 240)
        has_unpacked_extensions = bool(extension_dir or extension_dirs)
        args = [
            chrome_bin,
            "--headless=new",
            "--remote-debugging-address=127.0.0.1",
            "--remote-debugging-port=0",
            f"--user-data-dir={self.profile_dir}",
            "--profile-directory=Default",
            f"--disk-cache-dir={cache_dir}",
            f"--window-size={init_win_w},{init_win_h}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-crash-reporter",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-default-apps",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
        ]
        if has_unpacked_extensions:
            args.append("--enable-unsafe-extension-debugging")
        args.extend(["--", "about:blank"])
        # Keep the same keychain on old persistent previews. New ones use the automation keychain.
        marker = self.profile_dir / ".sf-mock-keychain"
        if self.is_persistent_profile:
            with chrome_profiles.lifecycle_lock(self.profile_dir.name, wait_timeout=60.0):
                if chrome_profiles.find_profile_processes(self.profile_dir, include_helpers=True):
                    raise RuntimeError("Chrome preview profile is already in use")
                if not (self.profile_dir / "Local State").exists():
                    marker.touch(mode=0o600)
                self._launch(args, chrome_env, mock_keychain=marker.exists())
        else:
            self._launch(args, chrome_env, mock_keychain=True)
        self._page_cdp: _CDPConnection | None = None
        self._browser_cdp: _CDPConnection | None = None

        try:
            self.debug_port, browser_ws_path = self._wait_for_devtools_port(timeout=10.0)
            if not chrome_profiles._owns_listener(self._proc.pid, self.debug_port):
                raise RuntimeError("Chrome preview debugger does not belong to the launched process")
            browser_ws_url = f"ws://127.0.0.1:{self.debug_port}{browser_ws_path}"
            self._browser_cdp = _CDPConnection(browser_ws_url)

            init_exts: list[tuple[Path, dict[str, Any]]] = []
            if extension_dirs:
                init_exts.extend(extension_dirs)
            elif extension_dir is not None:
                init_exts.append((extension_dir, extension_meta or {}))

            for edir, emeta in init_exts:
                self._load_unpacked_extension(edir, emeta)

            page_ws_url, page_tid = self._discover_page_ws_url(timeout=6.0)
            self.main_page_target_id = page_tid
            self._page_cdp = _CDPConnection(page_ws_url, on_event=self._handle_cdp_event)
            self._page_cdp.call("Page.enable")
            self._page_cdp.call("Runtime.enable")
            self._page_cdp.call("Log.enable")
            self._apply_viewport_locked()
            self._start_screencast_locked()

            if self.current_url and self.current_url != "about:blank":
                self._page_cdp.call("Page.navigate", {"url": self.current_url})
        except Exception as exc:
            try:
                self.close()
            except Exception as close_exc:
                if hasattr(exc, "add_note"):
                    exc.add_note(f"Cleanup close() also failed: {close_exc}")
            raise

    def _launch(self, args: list[str], env: dict[str, str], *, mock_keychain: bool) -> None:
        if mock_keychain:
            args.insert(1, "--use-mock-keychain")
        (self.profile_dir / "DevToolsActivePort").unlink(missing_ok=True)
        self._stderr_path = self.profile_dir / "chrome-stderr.log"
        try:
            self._stderr_fh = self._stderr_path.open("wb")
            self._proc = subprocess.Popen(
                args, stdout=subprocess.DEVNULL, stderr=self._stderr_fh,
                text=False, env=env, start_new_session=True,
            )
        except Exception:
            if self._stderr_fh:
                self._stderr_fh.close()
            if not self.is_persistent_profile:
                shutil.rmtree(self.profile_dir, ignore_errors=True)
            raise

    def _wait_for_devtools_port(self, timeout: float = 10.0) -> tuple[int, str]:
        port_file = self.profile_dir / "DevToolsActivePort"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                stderr_out = ""
                try:
                    if self._stderr_fh is not None:
                        self._stderr_fh.flush()
                    if self._stderr_path and self._stderr_path.is_file():
                        stderr_out = self._stderr_path.read_bytes()[-2048:].decode("utf-8", errors="ignore")[:400]
                except Exception:
                    pass
                raise RuntimeError(f"Chrome exited unexpectedly (code {self._proc.returncode}): {stderr_out}")
            if port_file.is_file():
                lines = [ln.strip() for ln in port_file.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
                if len(lines) >= 2 and lines[0].isdigit():
                    return int(lines[0]), lines[1]
            time.sleep(0.08)
        raise TimeoutError("Timed out waiting for Chrome DevToolsActivePort")

    def _discover_page_ws_url(self, timeout: float = 6.0) -> tuple[str, str]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with closing(http.client.HTTPConnection("127.0.0.1", self.debug_port, timeout=2.0)) as conn:
                    conn.request("GET", "/json/list")
                    with conn.getresponse() as resp:
                        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                for t in data:
                    if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                        return str(t["webSocketDebuggerUrl"]), str(t.get("id") or "")
            except Exception:
                pass
            time.sleep(0.1)
        raise TimeoutError("Timed out waiting for Chrome page target")

    def _sync_primary_ext_fields(self) -> None:
        if self.loaded_extensions:
            primary = self.loaded_extensions[-1]
            self.extension_id = str(primary.get("id") or "")
            self.extension_name = str(primary.get("name") or "")
            self.extension_popup_url = str(
                primary.get("popup_url") or primary.get("sidepanel_url") or primary.get("options_url") or ""
            )
        else:
            self.extension_id = ""
            self.extension_name = ""
            self.extension_popup_url = ""

    def _append_console_error(self, msg: str, url: str) -> None:
        with self._console_lock:
            self.console_errors.append({
                "level": "error",
                "message": msg[:600],
                "url": url,
                "ts": int(time.time() * 1000),
            })
            if len(self.console_errors) > 50:
                del self.console_errors[: len(self.console_errors) - 40]

    def _load_unpacked_extension(self, ext_dir: Path, meta: dict[str, Any] | None = None) -> dict[str, Any] | None:
        if not self._browser_cdp or not self._browser_cdp._alive:
            raise RuntimeError("Chrome browser CDP not connected")
        resolved_dir = ext_dir.resolve()
        parsed_meta = read_extension_manifest(
            resolved_dir,
            rel_path=str((meta or {}).get("path") or ""),
            project_slug=str((meta or {}).get("project") or ""),
            category=str((meta or {}).get("category") or ""),
        )
        eff = {**(parsed_meta or {}), **(meta or {})}
        try:
            # If the same directory is already loaded, uninstall first so fresh code takes effect
            for existing in list(self.loaded_extensions):
                if existing.get("abs_path") == str(resolved_dir):
                    try:
                        self._browser_cdp.call("Extensions.uninstall", {"id": existing["id"]}, timeout=5.0)
                    except Exception:
                        pass
                    self.loaded_extensions = [e for e in self.loaded_extensions if e.get("id") != existing["id"]]

            res = self._browser_cdp.call("Extensions.loadUnpacked", {"path": str(resolved_dir)}, timeout=8.0)
            ext_id = str(res.get("id") or "").strip()
            if not ext_id:
                raise RuntimeError("Chrome did not return an extension ID")

            default_popup = str(eff.get("default_popup") or "").lstrip("/")
            side_panel = str(eff.get("side_panel") or "").lstrip("/")
            options_page = str(eff.get("options_page") or "").lstrip("/")
            entry = {
                "id": ext_id,
                "name": str(eff.get("name") or resolved_dir.name)[:80],
                "version": str(eff.get("version") or ""),
                "manifest_version": int(eff.get("manifest_version") or 3),
                "path": str(eff.get("path") or str(resolved_dir)),
                "abs_path": str(resolved_dir),
                "project": str(eff.get("project") or ""),
                "default_popup": default_popup,
                "side_panel": side_panel,
                "options_page": options_page,
                "has_action": bool(eff.get("has_action", True)),
                "has_content_scripts": bool(eff.get("has_content_scripts", False)),
                "popup_url": f"chrome-extension://{ext_id}/{default_popup}" if default_popup else "",
                "sidepanel_url": f"chrome-extension://{ext_id}/{side_panel}" if side_panel else "",
                "options_url": f"chrome-extension://{ext_id}/{options_page}" if options_page else "",
            }
            self.loaded_extensions = [e for e in self.loaded_extensions if e.get("id") != ext_id]
            self.loaded_extensions.append(entry)
            self.extension_warning = ""
            self._sync_primary_ext_fields()
            return entry
        except Exception as exc:
            self.extension_warning = f"Extension load warning: {exc}"
            return None

    def load_extension(
        self,
        ext_dir: Path,
        meta: dict[str, Any] | None = None,
        *,
        reload_page: bool = True,
    ) -> dict[str, Any]:
        """Dynamically load an unpacked Chrome extension into the active session without losing the webpage."""
        self._touch()
        with self._lock:
            entry = self._load_unpacked_extension(ext_dir, meta)
            if not entry:
                raise RuntimeError(self.extension_warning or "Failed to load extension")
            if reload_page and self._page_cdp and self._page_cdp._alive and self.current_url != "about:blank":
                try:
                    self._page_cdp.call("Page.reload", {"ignoreCache": False}, timeout=5.0)
                except Exception:
                    pass
        return {"extension": entry, **self.status_dict()}

    def unload_extension(self, ext_id: str, *, reload_page: bool = False) -> dict[str, Any]:
        """Uninstall a loaded extension from the active Chrome session."""
        self._touch()
        eid = (ext_id or "").strip()
        if not eid:
            raise ValueError("Extension id is required")
        with self._lock:
            if self._ext_view and self._ext_view.extension_id == eid:
                self._ext_view.close(self._browser_cdp)
                self._ext_view = None
            if self._browser_cdp and self._browser_cdp._alive:
                try:
                    self._browser_cdp.call("Extensions.uninstall", {"id": eid}, timeout=5.0)
                except Exception as exc:
                    raise RuntimeError(f"Failed to uninstall extension {eid}: {exc}") from exc
            self.loaded_extensions = [e for e in self.loaded_extensions if e.get("id") != eid]
            self._sync_primary_ext_fields()
            if reload_page and self._page_cdp and self._page_cdp._alive and self.current_url != "about:blank":
                try:
                    self._page_cdp.call("Page.reload", {"ignoreCache": False}, timeout=5.0)
                except Exception:
                    pass
        return self.status_dict()

    def reload_extension(self, ext_id: str, *, reload_page: bool = True) -> dict[str, Any]:
        """Reload an unpacked extension from disk (e.g. after rebuild) and optionally refresh the active page."""
        self._touch()
        eid = (ext_id or "").strip()
        existing = next((e for e in self.loaded_extensions if e.get("id") == eid), None)
        if not existing:
            raise ValueError(f"Extension not loaded: {eid}")
        ext_dir = Path(existing["abs_path"])
        if not ext_dir.is_dir():
            raise ValueError(f"Extension directory no longer exists: {ext_dir}")
        reopen_kind = ""
        with self._lock:
            if self._ext_view and self._ext_view.extension_id == eid and self._ext_view.is_alive():
                reopen_kind = self._ext_view.kind
                self._ext_view.close(self._browser_cdp)
                self._ext_view = None
        result = self.load_extension(
            ext_dir,
            {"path": existing.get("path"), "project": existing.get("project")},
            reload_page=reload_page,
        )
        if reopen_kind and result.get("extension", {}).get("id"):
            try:
                time.sleep(0.35)
                self.trigger_extension_action(result["extension"]["id"], mode=reopen_kind)
            except Exception:
                pass
        return {**result, **self.status_dict()}

    def _get_active_tab_target_id(self) -> str | None:
        if not self._browser_cdp or not self._browser_cdp._alive:
            return None
        res = self._browser_cdp.call(
            "Target.getTargets",
            {"filter": [{"type": "tab", "exclude": False}]},
            timeout=5.0,
        )
        tabs = [t for t in (res.get("targetInfos") or []) if t.get("type") == "tab"]
        for t in tabs:
            emb = t.get("embedderData") or {}
            if emb.get("tabActive"):
                return str(t["targetId"])
        return str(tabs[0]["targetId"]) if tabs else None

    def _list_extension_page_targets(self, ext_id: str) -> list[dict[str, Any]]:
        if not self._browser_cdp or not self._browser_cdp._alive:
            return []
        res = self._browser_cdp.call(
            "Target.getTargets",
            {"filter": [{"type": "page", "exclude": False}]},
            timeout=4.0,
        )
        prefix = f"chrome-extension://{ext_id}/"
        return [
            t for t in (res.get("targetInfos") or [])
            if t.get("type") == "page" and str(t.get("url") or "").startswith(prefix)
        ]

    def trigger_extension_action(
        self,
        ext_id: str,
        *,
        mode: str = "action",
        width: int = 380,
        height: int = 720,
    ) -> dict[str, Any]:
        """
        Click the extension's Chrome toolbar action on the REAL active webpage tab (keeping the webpage live),
        and attach a side-by-side live view if a Side Panel / Popup / Options target opens.
        """
        self._touch()
        if not self._browser_cdp or not self._browser_cdp._alive:
            raise RuntimeError("Chrome session not active")
        eid = (ext_id or "").strip()
        entry = next((e for e in self.loaded_extensions if e.get("id") == eid), None)
        if not entry:
            raise ValueError(f"Extension not loaded: {eid}")

        req_mode = (mode or "action").strip().lower()
        if req_mode not in ("action", "popup", "sidepanel", "options"):
            req_mode = "action"

        result_flags: dict[str, Any] = {"triggered": False, "view_opened": False}
        with self._lock:
            if self._ext_view:
                self._ext_view.close(self._browser_cdp)
                self._ext_view = None

            self._sync_window_bounds_locked(extra_width=width + 100, min_height=height)

            # Options page: always open as a background extension target so the real webpage stays active
            if req_mode == "options":
                opt_url = entry.get("options_url")
                if not opt_url:
                    raise ValueError(f"Extension {entry['name']} has no options page")
                created = self._browser_cdp.call(
                    "Target.createTarget",
                    {"url": opt_url, "background": True},
                    timeout=5.0,
                )
                tid = str(created.get("targetId") or "")
                if not tid:
                    raise RuntimeError("Failed to create options target")
                self._ext_view = _ExtViewPanel(
                    debug_port=self.debug_port,
                    target_id=tid,
                    url=opt_url,
                    extension_id=eid,
                    extension_name=entry["name"],
                    kind="options",
                    width=max(width, 460),
                    height=height,
                    created_by_us=True,
                    on_console_error=self._append_console_error,
                    browser_cdp=self._browser_cdp,
                )
                result_flags = {"triggered": True, "view_opened": True}
            else:
                # Native Chrome toolbar click via Extensions.triggerAction on the REAL active webpage tab
                before_targets = self._list_extension_page_targets(eid)
                before_ids = {t["targetId"] for t in before_targets}
                tab_id = self._get_active_tab_target_id()
                triggered = False

                should_trigger = (
                    req_mode == "action"
                    or (req_mode == "sidepanel" and bool(entry.get("side_panel")))
                    or (req_mode == "popup" and bool(entry.get("default_popup")))
                )
                if should_trigger and tab_id:
                    try:
                        self._browser_cdp.call(
                            "Extensions.triggerAction",
                            {"id": eid, "targetId": tab_id},
                            timeout=5.0,
                        )
                        triggered = True
                    except Exception as exc:
                        if req_mode == "action" and not (entry.get("popup_url") or entry.get("sidepanel_url")):
                            raise RuntimeError(f"triggerAction failed: {exc}") from exc

                # Wait up to ~1.4s for Chrome to spawn the native popup / sidepanel target
                chosen_target: dict[str, Any] | None = None
                if triggered:
                    deadline = time.monotonic() + 1.4
                    while time.monotonic() < deadline:
                        cur_targets = self._list_extension_page_targets(eid)
                        new_targets = [t for t in cur_targets if t["targetId"] not in before_ids]
                        if new_targets:
                            chosen_target = new_targets[0]
                            break
                        if cur_targets and req_mode == "sidepanel":
                            chosen_target = cur_targets[0]
                        time.sleep(0.1)

                    # Side panel toggle recovery: if triggerAction toggled an existing side panel closed, trigger once more
                    if chosen_target is None and before_ids and (req_mode == "sidepanel" or entry.get("side_panel")):
                        cur_after = self._list_extension_page_targets(eid)
                        if not cur_after and tab_id:
                            try:
                                self._browser_cdp.call(
                                    "Extensions.triggerAction",
                                    {"id": eid, "targetId": tab_id},
                                    timeout=5.0,
                                )
                                deadline2 = time.monotonic() + 1.2
                                while time.monotonic() < deadline2:
                                    cur2 = self._list_extension_page_targets(eid)
                                    if cur2:
                                        chosen_target = cur2[0]
                                        break
                                    time.sleep(0.1)
                            except Exception:
                                pass

                if chosen_target:
                    t_url = str(chosen_target.get("url") or "")
                    kind = "sidepanel" if (entry.get("side_panel") and entry["side_panel"] in t_url) else "popup"
                    self._ext_view = _ExtViewPanel(
                        debug_port=self.debug_port,
                        target_id=str(chosen_target["targetId"]),
                        url=t_url,
                        extension_id=eid,
                        extension_name=entry["name"],
                        kind=kind,
                        width=width,
                        height=height,
                        created_by_us=False,
                        on_console_error=self._append_console_error,
                        browser_cdp=self._browser_cdp,
                    )
                    # Opening a native Side Panel resizes Chrome's main WebContents; re-apply metrics
                    # and restart screencast so both main webpage and extension view stay exact-sized.
                    if self._sync_window_bounds_locked(extra_width=width + 120, min_height=height):
                        time.sleep(0.2)
                    self._refresh_main_viewport_locked()
                    if kind == "sidepanel":
                        try:
                            self._ext_view.set_viewport(width, height)
                        except Exception:
                            pass
                    result_flags = {"triggered": True, "view_opened": True}
                else:
                    # Fallback for explicit popup/sidepanel request if triggerAction didn't spawn a target
                    fallback_url = ""
                    fallback_kind = req_mode
                    if req_mode == "popup" and entry.get("popup_url"):
                        fallback_url = entry["popup_url"]
                    elif req_mode == "sidepanel" and entry.get("sidepanel_url"):
                        fallback_url = entry["sidepanel_url"]
                    elif req_mode == "action" and not triggered:
                        fallback_url = entry.get("sidepanel_url") or entry.get("popup_url") or ""
                        fallback_kind = "sidepanel" if entry.get("sidepanel_url") else "popup"

                    if fallback_url:
                        created = self._browser_cdp.call(
                            "Target.createTarget",
                            {"url": fallback_url, "background": True},
                            timeout=5.0,
                        )
                        tid = str(created.get("targetId") or "")
                        if tid:
                            self._ext_view = _ExtViewPanel(
                                debug_port=self.debug_port,
                                target_id=tid,
                                url=fallback_url,
                                extension_id=eid,
                                extension_name=entry["name"],
                                kind=fallback_kind,
                                width=width,
                                height=height,
                                created_by_us=True,
                                on_console_error=self._append_console_error,
                                browser_cdp=self._browser_cdp,
                            )
                            result_flags = {"triggered": triggered, "view_opened": True}
                        else:
                            result_flags = {"triggered": triggered, "view_opened": False}
                    else:
                        if triggered:
                            self._refresh_main_viewport_locked()
                        result_flags = {"triggered": triggered, "view_opened": False}

        return {**result_flags, **self.status_dict()}

    def get_extension_view(self) -> _ExtViewPanel | None:
        with self._lock:
            v = self._ext_view
            if v is not None and not v.is_alive():
                self._ext_view = None
                return None
            return v

    def resize_extension_view(self, width: int, height: int) -> dict[str, Any] | None:
        self._touch()
        with self._lock:
            ev = self._ext_view
            if ev is None or not ev.is_alive():
                self._ext_view = None
                return None
            grew = self._sync_window_bounds_locked(extra_width=int(width) + 100, min_height=int(height))
            stat = ev.set_viewport(width, height)
            if grew:
                self._refresh_main_viewport_locked()
            return stat

    def close_extension_view(self) -> dict[str, Any]:
        self._touch()
        with self._lock:
            if self._ext_view:
                self._ext_view.close(self._browser_cdp)
                self._ext_view = None
        return self.status_dict()

    def _schedule_title_refresh(self) -> None:
        with self._title_refresh_lock:
            if self._closed:
                return
            if self._title_refresh_running:
                self._title_refresh_pending = True
                return
            self._title_refresh_running = True
            self._title_refresh_pending = False
        threading.Thread(target=self._refresh_title_bg, daemon=True).start()

    def _handle_cdp_event(self, method: str, params: dict[str, Any]) -> None:
        if method == "Page.screencastFrame":
            sid = params.get("sessionId")
            data_b64 = params.get("data") or ""
            if sid is not None and self._page_cdp:
                self._page_cdp.send_async("Page.screencastFrameAck", {"sessionId": sid})
            if data_b64:
                try:
                    raw = base64.b64decode(data_b64)
                except Exception:
                    return
                with self._frame_cond:
                    self._latest_frame = raw
                    self._frame_seq += 1
                    self._frame_cond.notify_all()
        elif method == "Page.frameNavigated":
            frame = params.get("frame") or {}
            if not frame.get("parentId") and frame.get("url"):
                self.current_url = str(frame["url"])
                self._schedule_title_refresh()
        elif method == "Page.navigatedWithinDocument":
            if params.get("url"):
                self.current_url = str(params["url"])
                self._schedule_title_refresh()
        elif method == "Page.loadEventFired":
            self._schedule_title_refresh()
        elif method == "Runtime.consoleAPICalled":
            ctype = str(params.get("type") or "")
            if ctype in ("error", "assert"):
                args = params.get("args") or []
                parts = []
                for a in args[:6]:
                    if "value" in a:
                        parts.append(str(a["value"]))
                    elif "description" in a:
                        parts.append(str(a["description"]))
                msg = " ".join(parts).strip()[:600] or "console.error"
                self._append_console_error(msg, self.current_url)
        elif method == "Runtime.exceptionThrown":
            det = params.get("exceptionDetails") or {}
            exc_obj = det.get("exception") or {}
            msg = str(exc_obj.get("description") or det.get("text") or "Uncaught Exception")[:600]
            self._append_console_error(msg, str(det.get("url") or self.current_url))

    def _refresh_title_bg(self) -> None:
        try:
            while True:
                cdp = self._page_cdp
                if not cdp or not cdp._alive or self._closed:
                    return
                try:
                    meta = cdp.call(
                        "Runtime.evaluate",
                        {"expression": "({url: location.href, title: document.title})", "returnByValue": True},
                        timeout=2.0,
                    )
                    val = (meta.get("result") or {}).get("value")
                    if isinstance(val, dict):
                        if val.get("url"):
                            self.current_url = str(val["url"])
                        if "title" in val:
                            self.title = str(val["title"] or "")
                except Exception:
                    pass
                with self._title_refresh_lock:
                    if not self._title_refresh_pending or self._closed:
                        self._title_refresh_running = False
                        return
                    self._title_refresh_pending = False
        finally:
            with self._title_refresh_lock:
                self._title_refresh_running = False

    def _sync_window_bounds_locked(self, *, extra_width: int = 0, min_height: int = 0) -> bool:
        """Keep Chrome's browser window large enough for main page + native Side Panel + top chrome."""
        if not self._browser_cdp or not self._browser_cdp._alive or not self.main_page_target_id:
            return False
        ext_w = int(extra_width)
        ext_h = int(min_height)
        if self._ext_view and self._ext_view.is_alive():
            ext_w = max(ext_w, self._ext_view.width + 120)
            ext_h = max(ext_h, self._ext_view.height)
        elif self.loaded_extensions:
            ext_w = max(ext_w, 520)
        target_w = max(800, min(3840, self.width + ext_w + 40))
        target_h = max(600, min(2400, max(self.height, ext_h) + 240))
        try:
            win = self._browser_cdp.call(
                "Browser.getWindowForTarget",
                {"targetId": self.main_page_target_id},
                timeout=3.0,
            )
            wid = win.get("windowId")
            cur = win.get("bounds") or {}
            if wid is not None and (
                int(cur.get("width") or 0) < target_w
                or int(cur.get("height") or 0) < target_h
            ):
                self._browser_cdp.call(
                    "Browser.setWindowBounds",
                    {
                        "windowId": wid,
                        "bounds": {
                            "width": target_w,
                            "height": target_h,
                            "windowState": "normal",
                        },
                    },
                    timeout=3.0,
                )
                return True
        except Exception:
            pass
        return False

    def _apply_viewport_locked(self) -> None:
        if not self._page_cdp:
            return
        self._page_cdp.call("Emulation.setDeviceMetricsOverride", {
            "width": self.width,
            "height": self.height,
            "deviceScaleFactor": 1,
            "mobile": self.width <= 480,
            "screenWidth": self.width,
            "screenHeight": self.height,
        })

    def _refresh_main_viewport_locked(self) -> None:
        if not self._page_cdp or not self._page_cdp._alive:
            return
        try:
            self._page_cdp.call("Page.stopScreencast", timeout=3.0)
        except Exception:
            pass
        try:
            self._page_cdp.call("Emulation.clearDeviceMetricsOverride", timeout=3.0)
            time.sleep(0.06)
        except Exception:
            pass
        self._apply_viewport_locked()
        self._start_screencast_locked()

    def _start_screencast_locked(self) -> None:
        if not self._page_cdp:
            return
        try:
            self._page_cdp.call("Page.startScreencast", {
                "format": "jpeg",
                "quality": 68,
                "maxWidth": self.width,
                "maxHeight": self.height,
                "everyNthFrame": 1,
            }, timeout=5.0)
        except Exception:
            pass

    def _touch(self) -> None:
        self.last_activity = time.monotonic()

    def status_dict(self) -> dict[str, Any]:
        ev = self.get_extension_view()
        with self._console_lock:
            recent_errors = list(self.console_errors[-25:])
        return {
            "running": self.is_alive(),
            "session_id": self.session_id,
            "owner_id": getattr(self, "owner_id", "default"),
            "task_label": getattr(self, "task_label", ""),
            "url": self.current_url,
            "title": self.title,
            "width": self.width,
            "height": self.height,
            "extension_id": self.extension_id,
            "extension_name": self.extension_name,
            "extension_popup_url": self.extension_popup_url,
            "extension_warning": self.extension_warning,
            "extensions": list(self.loaded_extensions),
            "ext_view": ev.status_dict() if ev else None,
            "persistent_profile": self.is_persistent_profile,
            "console_errors": recent_errors,
        }

    def is_alive(self) -> bool:
        return self._proc.poll() is None and self._page_cdp is not None and self._page_cdp._alive

    def navigate(self, url: str) -> dict[str, Any]:
        valid = validate_preview_url(url)
        self._touch()
        cdp = self._page_cdp
        if not cdp or not cdp._alive:
            raise RuntimeError("Session closed")
        cdp.call("Page.navigate", {"url": valid})
        self.current_url = valid
        return self.status_dict()

    def history_step(self, delta: int) -> dict[str, Any]:
        self._touch()
        cdp = self._page_cdp
        if not cdp or not cdp._alive:
            raise RuntimeError("Session closed")
        hist = cdp.call("Page.getNavigationHistory")
        idx = int(hist.get("currentIndex") or 0)
        entries = hist.get("entries") or []
        target = idx + (1 if delta > 0 else -1)
        if 0 <= target < len(entries):
            entry = entries[target]
            cdp.call("Page.navigateToHistoryEntry", {"entryId": entry["id"]})
            self.current_url = str(entry.get("url") or self.current_url)
        return self.status_dict()

    def reload(self) -> dict[str, Any]:
        self._touch()
        cdp = self._page_cdp
        if not cdp or not cdp._alive:
            raise RuntimeError("Session closed")
        cdp.call("Page.reload", {"ignoreCache": False})
        return self.status_dict()

    def set_viewport(self, width: int, height: int) -> dict[str, Any]:
        with self._lock:
            self._touch()
            self.width = max(240, min(2560, int(width)))
            self.height = max(240, min(2400, int(height)))
            if self._page_cdp:
                self._sync_window_bounds_locked()
                self._refresh_main_viewport_locked()
        return self.status_dict()

    def dispatch_input(self, payload: dict[str, Any]) -> None:
        self._touch()
        cdp = self._page_cdp
        if not cdp or not cdp._alive:
            raise RuntimeError("Session closed")
        _dispatch_cdp_input(cdp, payload, self.width, self.height)

    def wait_for_frame(self, last_seq: int, timeout: float = 15.0) -> tuple[int, bytes]:
        """Block until a newer screencast JPEG frame arrives (push-based, zero polling)."""
        self._touch()
        with self._frame_cond:
            if self._frame_seq > last_seq and self._latest_frame:
                return self._frame_seq, self._latest_frame
            if last_seq == 0 and not self._latest_frame and not self._closed:
                # Wait briefly for Chrome's initial screencast frame before falling back once
                self._frame_cond.wait(timeout=0.45)
                if self._frame_seq > 0 and self._latest_frame:
                    return self._frame_seq, self._latest_frame

        if last_seq == 0 and not self._latest_frame and self.is_alive():
            try:
                raw, _ = self.capture_frame_jpeg(quality=68, force_capture=True)
                if raw:
                    with self._frame_cond:
                        if not self._latest_frame:
                            self._latest_frame = raw
                            self._frame_seq += 1
                        return self._frame_seq, self._latest_frame
            except Exception:
                pass

        with self._frame_cond:
            if self._frame_seq <= last_seq and not self._closed and self.is_alive():
                self._frame_cond.wait(timeout=timeout)
            return self._frame_seq, self._latest_frame

    def capture_frame_jpeg(self, quality: int = 72, *, force_capture: bool = False) -> tuple[bytes, dict[str, Any]]:
        self._touch()
        if not force_capture:
            with self._frame_cond:
                if self._latest_frame:
                    return self._latest_frame, self.status_dict()
        cdp = self._page_cdp
        if not cdp or not cdp._alive:
            raise RuntimeError("Session closed")
        res = cdp.call(
            "Page.captureScreenshot",
            {"format": "jpeg", "quality": max(35, min(95, int(quality)))},
            timeout=8.0,
        )
        data_b64 = res.get("data") or ""
        raw = base64.b64decode(data_b64) if data_b64 else b""
        if raw:
            with self._frame_cond:
                self._latest_frame = raw
                self._frame_seq += 1
                self._frame_cond.notify_all()
        return raw, self.status_dict()

    def capture_screenshot_png(self, rect: dict[str, Any] | None = None) -> bytes:
        self._touch()
        cdp = self._page_cdp
        if not cdp or not cdp._alive:
            raise RuntimeError("Session closed")
        res = cdp.call("Page.captureScreenshot", {"format": "png"}, timeout=10.0)
        png_bytes = base64.b64decode(res.get("data") or "")
        self._last_png = png_bytes
        if rect and HAS_PIL and png_bytes:
            try:
                img = Image.open(io.BytesIO(png_bytes))
                iw, ih = img.size
                sx = iw / max(1.0, float(self.width or iw))
                sy = ih / max(1.0, float(self.height or ih))
                pad_x = max(8, int(round(16 * sx)))
                pad_y = max(8, int(round(16 * sy)))
                rx = float(rect.get("x", 0) or 0) * sx
                ry = float(rect.get("y", 0) or 0) * sy
                rw = max(16.0, float(rect.get("width", 100) or 100)) * sx
                rh = max(16.0, float(rect.get("height", 40) or 40)) * sy
                x1 = max(0, min(iw - 1, int(round(rx)) - pad_x))
                y1 = max(0, min(ih - 1, int(round(ry)) - pad_y))
                x2 = max(x1 + 1, min(iw, int(round(rx + rw)) + pad_x))
                y2 = max(y1 + 1, min(ih, int(round(ry + rh)) + pad_y))
                if x2 > x1 + 4 and y2 > y1 + 4:
                    cropped = img.crop((x1, y1, x2, y2))
                    buf = io.BytesIO()
                    cropped.save(buf, format="PNG")
                    return buf.getvalue()
            except Exception:
                pass
        return png_bytes

    def inspect_point(self, x: float, y: float, *, light: bool = False) -> dict[str, Any] | None:
        self._touch()
        cdp = self._page_cdp
        if not cdp or not cdp._alive:
            raise RuntimeError("Session closed")
        cx = max(0.0, min(float(self.width or 1920), float(x)))
        cy = max(0.0, min(float(self.height or 1440), float(y)))
        args_json = json.dumps({"x": cx, "y": cy})
        if light:
            expr = (
                "(function(args){\n"
                "  var el = document.elementFromPoint(args.x, args.y);\n"
                "  var g = 0;\n"
                "  while (el && el.shadowRoot && typeof el.shadowRoot.elementFromPoint === 'function' && g < 6) {\n"
                "    var inner = el.shadowRoot.elementFromPoint(args.x, args.y);\n"
                "    if (!inner || inner === el) break;\n"
                "    el = inner; g += 1;\n"
                "  }\n"
                "  if (!el || el.nodeType !== 1) return null;\n"
                "  var r = el.getBoundingClientRect();\n"
                "  var rawCls = typeof el.className === 'string' ? el.className : '';\n"
                "  var c0 = rawCls.trim().split(/\\s+/).filter(Boolean)[0] || '';\n"
                "  return {\n"
                "    type: 'element',\n"
                "    tag: (el.tagName || '').toLowerCase(),\n"
                "    id: typeof el.id === 'string' ? el.id.trim() : '',\n"
                "    classes: c0 ? [c0] : [],\n"
                "    rect: { x: Math.round(r.left), y: Math.round(r.top), width: Math.round(r.width), height: Math.round(r.height) }\n"
                "  };\n"
                f"}})({args_json})"
            )
            res = cdp.call("Runtime.evaluate", {"expression": expr, "returnByValue": True}, timeout=2.0)
        else:
            expr = (
                "(function(args){\n"
                f"{ELEMENT_EXTRACT_JS_FN}\n"
                "  var el = __sfDeepElementFromPoint(args.x, args.y);\n"
                "  return __sfExtractElementInfo(el);\n"
                f"}})({args_json})"
            )
            res = cdp.call("Runtime.evaluate", {"expression": expr, "returnByValue": True}, timeout=3.5)
        val = (res.get("result") or {}).get("value")
        return val if isinstance(val, dict) else None

    def inspect_region(self, rect: dict[str, Any]) -> dict[str, Any] | None:
        """Inspect a dragged rectangle region safely with validated bounds and deterministic cap."""
        self._touch()
        cdp = self._page_cdp
        if not cdp or not cdp._alive:
            raise RuntimeError("Session closed")
        if not isinstance(rect, dict):
            raise ValueError("rect object is required")
        vw = float(self.width or 1280)
        vh = float(self.height or 800)
        rx = max(0.0, min(vw, float(rect.get("x") or 0.0)))
        ry = max(0.0, min(vh, float(rect.get("y") or 0.0)))
        rw = max(4.0, min(vw - rx, float(rect.get("width") or 0.0)))
        rh = max(4.0, min(vh - ry, float(rect.get("height") or 0.0)))
        args_json = json.dumps({"x": rx, "y": ry, "width": rw, "height": rh, "maxEls": MAX_REGION_ELEMENTS})
        expr = (
            "(function(args){\n"
            f"{ELEMENT_EXTRACT_JS_FN}\n"
            "  return __sfExtractRegionInfo(args.x, args.y, args.width, args.height, args.maxEls);\n"
            f"}})({args_json})"
        )
        res = cdp.call("Runtime.evaluate", {"expression": expr, "returnByValue": True}, timeout=3.0)
        val = (res.get("result") or {}).get("value")
        return val if isinstance(val, dict) else None

    def inspect_selector(
        self,
        selector: str,
        shadow_host_selectors: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """Inspect a specific DOM selector (e.g. parent stepping) with strict validation and JSON arg passing."""
        self._touch()
        cdp = self._page_cdp
        if not cdp or not cdp._alive:
            raise RuntimeError("Session closed")
        sel = str(selector or "").strip()
        if not sel or len(sel) > 512 or any(ord(ch) < 32 for ch in sel):
            raise ValueError("Invalid CSS selector")
        hosts: list[str] = []
        if isinstance(shadow_host_selectors, list):
            for raw_h in shadow_host_selectors[:4]:
                hs = str(raw_h or "").strip()
                if not hs or len(hs) > 256 or any(ord(ch) < 32 for ch in hs):
                    raise ValueError("Invalid shadow host selector")
                hosts.append(hs)
        args_json = json.dumps({"selector": sel, "shadowHostSelectors": hosts})
        expr = (
            "(function(args){\n"
            f"{ELEMENT_EXTRACT_JS_FN}\n"
            "  var el = __sfResolveSelector(args.selector, args.shadowHostSelectors);\n"
            "  return __sfExtractElementInfo(el);\n"
            f"}})({args_json})"
        )
        res = cdp.call("Runtime.evaluate", {"expression": expr, "returnByValue": True}, timeout=3.0)
        val = (res.get("result") or {}).get("value")
        return val if isinstance(val, dict) else None

    def query_pin_state(self, items: list[Any]) -> dict[str, Any]:
        """Resolve live rects for pinned selectors (shadow-aware) + current page scroll offset."""
        self._touch()
        cdp = self._page_cdp
        if not cdp or not cdp._alive:
            return {"rects": {}, "scroll": {"x": 0, "y": 0}}
        normalized: list[dict[str, Any]] = []
        for item in (items or [])[:30]:
            if isinstance(item, str):
                s = item.strip()
                if s and len(s) <= 512:
                    normalized.append({"key": s, "selector": s, "shadowHostSelectors": []})
            elif isinstance(item, dict):
                s = str(item.get("selector") or "").strip()
                k = str(item.get("key") or s).strip()
                hs = [
                    str(h).strip()
                    for h in (item.get("shadowHostSelectors") or [])[:4]
                    if isinstance(h, str) and 0 < len(h.strip()) <= 256
                ]
                if s and len(s) <= 512 and k:
                    normalized.append({"key": k, "selector": s, "shadowHostSelectors": hs})
        args_json = json.dumps({"items": normalized})
        expr = (
            "(function(args){\n"
            "  function resolveSel(selector, hosts) {\n"
            "    var root = document;\n"
            "    if (Array.isArray(hosts) && hosts.length) {\n"
            "      for (var i = 0; i < hosts.length && i < 6; i++) {\n"
            "        var h = null;\n"
            "        try { h = root.querySelector(hosts[i]); } catch (_) { return null; }\n"
            "        if (!h || !h.shadowRoot) return null;\n"
            "        root = h.shadowRoot;\n"
            "      }\n"
            "    }\n"
            "    try { return root.querySelector(selector); } catch (_) { return null; }\n"
            "  }\n"
            "  var out = {};\n"
            "  var items = args.items || [];\n"
            "  for (var i = 0; i < items.length; i++) {\n"
            "    var it = items[i];\n"
            "    var el = resolveSel(it.selector, it.shadowHostSelectors);\n"
            "    if (el) {\n"
            "      var r = el.getBoundingClientRect();\n"
            "      out[it.key] = { x: Math.round(r.left), y: Math.round(r.top), width: Math.round(r.width), height: Math.round(r.height) };\n"
            "    } else {\n"
            "      out[it.key] = null;\n"
            "    }\n"
            "  }\n"
            "  return { rects: out, scroll: { x: Math.round(window.scrollX || 0), y: Math.round(window.scrollY || 0) } };\n"
            f"}})({args_json})"
        )
        res = cdp.call("Runtime.evaluate", {"expression": expr, "returnByValue": True}, timeout=3.0)
        val = (res.get("result") or {}).get("value")
        if isinstance(val, dict):
            return {
                "rects": val.get("rects") if isinstance(val.get("rects"), dict) else {},
                "scroll": val.get("scroll") if isinstance(val.get("scroll"), dict) else {"x": 0, "y": 0},
            }
        return {"rects": {}, "scroll": {"x": 0, "y": 0}}

    def query_pin_rects(self, selectors: list[str]) -> dict[str, dict[str, int] | None]:
        if not selectors:
            return {}
        return self.query_pin_state(selectors).get("rects") or {}

    def _shutdown_browser_process(self, *, wait_helpers: bool = True) -> bool:
        ev = None
        acquired = self._lock.acquire(timeout=1.5)
        try:
            ev = self._ext_view
            self._ext_view = None
        finally:
            if acquired:
                self._lock.release()
        try:
            if ev is not None:
                ev.close(self._browser_cdp)
        except Exception:
            pass
        try:
            if self._page_cdp:
                self._page_cdp.close()
        except Exception:
            pass
        proc = self._proc
        try:
            if proc.poll() is None and self._browser_cdp:
                if self.is_persistent_profile:
                    time.sleep(chrome_profiles.DEFAULT_COOKIE_FLUSH_SETTLE)
                # Browser.close may drop the socket before acknowledging. Wait for the child either way.
                try:
                    self._browser_cdp.call("Browser.close", timeout=3.0)
                except (OSError, RuntimeError):
                    pass
                try:
                    proc.wait(timeout=chrome_profiles.DEFAULT_GRACEFUL_CLOSE_TIMEOUT)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            try:
                if self._browser_cdp:
                    try:
                        self._browser_cdp.close()
                    except Exception:
                        pass
                self._page_cdp = None
                self._browser_cdp = None
                try:
                    if proc.poll() is None and self.is_persistent_profile and chrome_profiles._terminate_macos_app(proc.pid):
                        try:
                            proc.wait(timeout=10.0)
                        except subprocess.TimeoutExpired:
                            pass
                except Exception:
                    pass
                # Popen owns only the main process. Signalling the group interrupts Network Service writes.
                for stop, timeout in ((proc.terminate, 10.0), (proc.kill, 2.0)):
                    if proc.poll() is not None:
                        break
                    try:
                        stop()
                        proc.wait(timeout=timeout)
                    except (ProcessLookupError, subprocess.TimeoutExpired):
                        pass
            finally:
                if self._stderr_fh is not None:
                    try:
                        self._stderr_fh.close()
                    except Exception:
                        pass
                    self._stderr_fh = None
        if not wait_helpers:
            return proc.poll() is not None
        return proc.poll() is not None and chrome_profiles._wait_for_helpers_exit(self.profile_dir)

    def close(self) -> None:
        with self._frame_cond:
            if self._closed:
                return
            self._closed = True
            self._frame_cond.notify_all()
        if self.is_persistent_profile:
            shutdown_ok = False
            lock_acquired = False
            try:
                with chrome_profiles.lifecycle_lock(self.profile_dir.name, wait_timeout=45.0):
                    lock_acquired = True
                    shutdown_ok = self._shutdown_browser_process(wait_helpers=True)
            except (chrome_profiles.ProfileLockError, OSError):
                if not lock_acquired:
                    try:
                        self._shutdown_browser_process(wait_helpers=False)
                    except Exception:
                        pass
                raise
        else:
            shutdown_ok = self._shutdown_browser_process(wait_helpers=True)
        if not shutdown_ok:
            raise RuntimeError("Chrome preview shutdown is incomplete. Profile kept intact.")
        if (not self.is_persistent_profile and self.profile_dir.parent == WD_BLACK_PROFILES
                and self.profile_dir.name.startswith("sf-preview-chrome-")):
            shutil.rmtree(self.profile_dir, ignore_errors=True)


class CDPBrowserManager:
    """Global singleton capping Real Chrome preview to 1 active session (24GB RAM guardrail)."""

    IDLE_TIMEOUT_SECONDS = 900.0  # 15 minutes

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._session: CDPBrowserSession | None = None
        self._reaper = threading.Thread(target=self._reaper_loop, daemon=True, name="PreviewCDPReaper")
        self._reaper.start()
        atexit.register(self.stop_session)

    def active_debug_port(self) -> int | None:
        with self._lock:
            sess = self._session
            return getattr(sess, "debug_port", None) if sess is not None else None

    def _reaper_loop(self) -> None:
        while True:
            time.sleep(30.0)
            with self._lock:
                sess = self._session
                should_reap = sess is not None and (
                    not sess.is_alive() or (time.monotonic() - sess.last_activity) > self.IDLE_TIMEOUT_SECONDS
                )
            if not should_reap:
                continue
            with self._lifecycle_lock:
                to_close: CDPBrowserSession | None = None
                with self._lock:
                    sess = self._session
                    if sess is not None and (
                        not sess.is_alive() or (time.monotonic() - sess.last_activity) > self.IDLE_TIMEOUT_SECONDS
                    ):
                        self._session = None
                        to_close = sess
                if to_close is not None:
                    try:
                        to_close.close()
                    except Exception:
                        pass

    def start_session(
        self,
        *,
        url: str,
        width: int = 1280,
        height: int = 800,
        extension_dir: Path | None = None,
        extension_meta: dict[str, Any] | None = None,
        extension_dirs: list[tuple[Path, dict[str, Any]]] | None = None,
        persistent_profile_key: str = "",
        owner_id: str = "",
        task_label: str = "",
        force_takeover: bool = False,
    ) -> dict[str, Any]:
        req_owner = str(owner_id or "default")
        with self._lifecycle_lock:
            with self._lock:
                cur = self._session
            if cur is not None and cur.is_alive():
                same_owner = bool(owner_id and cur.owner_id == req_owner)
                if not force_takeover and not same_owner:
                    raise CDPSessionBusyError(
                        f"Chrome preview session '{cur.session_id}' (task={cur.task_label or 'active'}) is currently busy. "
                        "Confirm force_takeover=true to replace the active session.",
                        cur.status_dict(),
                    )
            with self._lock:
                old = self._session
                self._session = None
            if old is not None:
                old.close()
            sess = CDPBrowserSession(
                url=url,
                width=width,
                height=height,
                extension_dir=extension_dir,
                extension_meta=extension_meta,
                extension_dirs=extension_dirs,
                persistent_profile_key=persistent_profile_key,
                owner_id=req_owner,
                task_label=str(task_label or ""),
            )
            displaced: CDPBrowserSession | None = None
            with self._lock:
                displaced = self._session
                self._session = sess
            if displaced is not None and displaced is not sess:
                try:
                    displaced.close()
                except Exception:
                    pass
            return sess.status_dict()

    def get_session(self) -> CDPBrowserSession | None:
        with self._lock:
            sess = self._session
            if sess is None or sess.is_alive():
                return sess
        with self._lifecycle_lock:
            dead: CDPBrowserSession | None = None
            with self._lock:
                sess = self._session
                if sess is not None and not sess.is_alive():
                    dead = sess
                    self._session = None
                    sess = None
            if dead is not None:
                try:
                    dead.close()
                except Exception:
                    pass
            return sess

    def status(self) -> dict[str, Any]:
        global _CHROME_BIN_CACHED
        sess = self.get_session()
        if not _CHROME_BIN_CACHED[0]:
            _CHROME_BIN_CACHED = (True, find_chrome_binary())
        chrome_bin = _CHROME_BIN_CACHED[1]
        if not sess:
            return {
                "ok": True,
                "running": False,
                "chrome_available": bool(chrome_bin),
                "has_pil": HAS_PIL,
            }
        return {
            "ok": True,
            "chrome_available": bool(chrome_bin),
            "has_pil": HAS_PIL,
            **sess.status_dict(),
        }

    def stop_session(self) -> dict[str, Any]:
        with self._lifecycle_lock:
            with self._lock:
                old = self._session
                self._session = None
            if old is not None:
                old.close()
            return {"ok": True, "running": False}


_CDP_MANAGER = CDPBrowserManager()


def get_cdp_manager() -> CDPBrowserManager:
    return _CDP_MANAGER
