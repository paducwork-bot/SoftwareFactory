"""Route registry and subdomain contract for the SoftwareFactory Wildcard Preview Router.

Manages isolated 1-level preview hostnames of the form `p-<name>-<code>.<domain>`
(default `mexxai.com`, compatible with Cloudflare Free Universal SSL `*.mexxai.com`).

Security invariants:
  - Routes live outside Git under `/Volumes/WD_BLACK/System/SoftwareFactory/preview-routes.json`
    (mode 0600, already hard-denied to sandboxed agents in `control_plane/sandbox.py`).
  - Only ports inside `PREVIEW_PORT_MIN..PREVIEW_PORT_MAX` (default 3240-3299) are accepted;
    reserved control/DB/CDP/AI-gateway ports and caller-supplied static tunnel ports are rejected.
  - Subdomains MUST match `PREVIEW_SUBDOMAIN_RE` (`p-<name>-<code>`), preventing collisions with
    production names (e.g. `marketing`, `softwarefactory`) and with `:3457` port previews (`p-<port>`).
  - Never mutates `~/.cloudflared/config.yml` or runs `cloudflared`.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import sys
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

_DASHBOARD_DIR = Path(__file__).resolve().parent
if str(_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(_DASHBOARD_DIR))

from ssrf_policy import get_reserved_control_ports  # noqa: E402

DEFAULT_PREVIEW_DOMAIN = "mexxai.com"
DEFAULT_PREVIEW_ROUTER_PORT = 3458
DEFAULT_PREVIEW_ROUTES_FILE = Path("/Volumes/WD_BLACK/System/SoftwareFactory/preview-routes.json")
PREVIEW_PORT_MIN = 3240
PREVIEW_PORT_MAX = 3299
PREVIEW_CODE_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
DEFAULT_PREVIEW_CODE_LENGTH = 5
PREVIEW_ROUTER_HEALTH_PATH = "/__sf_preview_router_health"

# 1-level DNS label: p-<name>-<code>, total length 8..49 (<= 63 RFC 1123 limit).
# Requires a hyphen between <name> and <code> so it cannot collide with `p-<port>` (:3457).
PREVIEW_SUBDOMAIN_RE = re.compile(r"^p-[a-z0-9](?:[a-z0-9-]{0,36}[a-z0-9])?-[a-z0-9]{4,8}$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def get_preview_domain() -> str:
    raw = str(os.environ.get("SF_PREVIEW_ROUTER_DOMAIN") or DEFAULT_PREVIEW_DOMAIN).strip().lower().strip(".")
    if not raw or not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", raw):
        return DEFAULT_PREVIEW_DOMAIN
    return raw


def get_preview_router_port() -> int:
    try:
        val = int(os.environ.get("SF_PREVIEW_ROUTER_PORT") or DEFAULT_PREVIEW_ROUTER_PORT)
        if 1024 <= val <= 65535:
            return val
    except (TypeError, ValueError):
        pass
    return DEFAULT_PREVIEW_ROUTER_PORT


def get_preview_routes_file(default_path: Path | None = None) -> Path:
    override = str(os.environ.get("SF_PREVIEW_ROUTES_FILE") or "").strip()
    if override:
        return Path(override)
    return Path(default_path) if default_path is not None else DEFAULT_PREVIEW_ROUTES_FILE


def get_preview_port_bounds() -> tuple[int, int]:
    lo, hi = PREVIEW_PORT_MIN, PREVIEW_PORT_MAX
    try:
        env_lo = int(os.environ.get("SF_PREVIEW_PORT_MIN") or 0)
        if 1024 <= env_lo <= 65535:
            lo = env_lo
    except (TypeError, ValueError):
        pass
    try:
        env_hi = int(os.environ.get("SF_PREVIEW_PORT_MAX") or 0)
        if 1024 <= env_hi <= 65535:
            hi = env_hi
    except (TypeError, ValueError):
        pass
    if lo > hi:
        return PREVIEW_PORT_MIN, PREVIEW_PORT_MAX
    return lo, hi


def strip_preview_domain(raw: str, domain: str = "") -> str:
    dom = (domain or get_preview_domain()).strip().lower().strip(".")
    val = str(raw or "").strip().lower()
    if "://" in val:
        val = val.split("://", 1)[1]
    val = val.split("/", 1)[0].split(":", 1)[0].strip().strip(".")
    suffix = f".{dom}"
    if dom and val.endswith(suffix):
        val = val[: -len(suffix)]
    return val


def is_preview_subdomain(value: str, domain: str = "") -> bool:
    label = strip_preview_domain(value, domain=domain)
    return bool(label and len(label) <= 63 and "--" not in label and PREVIEW_SUBDOMAIN_RE.fullmatch(label))


def is_preview_hostname(hostname: str, domain: str = "") -> bool:
    dom = (domain or get_preview_domain()).strip().lower().strip(".")
    host = str(hostname or "").strip().lower().split(":", 1)[0].strip(".")
    suffix = f".{dom}"
    if not host.endswith(suffix):
        return False
    label = host[: -len(suffix)]
    return "." not in label and is_preview_subdomain(label, domain=dom)


def generate_preview_code(length: int = DEFAULT_PREVIEW_CODE_LENGTH) -> str:
    n = max(4, min(8, int(length or DEFAULT_PREVIEW_CODE_LENGTH)))
    return "".join(secrets.choice(PREVIEW_CODE_ALPHABET) for _ in range(n))


def slugify_preview_label(raw: str, *, max_len: int = 24, domain: str = "") -> str:
    base = strip_preview_domain(raw, domain=domain)
    if not base:
        return ""
    base = base.replace("đ", "d").replace("Đ", "d")
    normalized = unicodedata.normalize("NFKD", base).encode("ascii", "ignore").decode("ascii").lower()
    cleaned = re.sub(r"[^a-z0-9]+", "-", normalized).strip("-")
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip("-")
    return cleaned


def build_preview_subdomain(
    requested: str = "",
    *,
    fallback_slug: str = "",
    existing: Iterable[str] = (),
    code_length: int = DEFAULT_PREVIEW_CODE_LENGTH,
    domain: str = "",
) -> str:
    """Build a unique `p-<name>-<code>` subdomain from optional user input or fallback slug.

    If `requested` is already a valid `p-<name>-<code>` and does not collide with `existing`,
    it is preserved as-is.
    """
    dom = (domain or get_preview_domain()).strip().lower().strip(".")
    taken = {strip_preview_domain(item, domain=dom) for item in existing if str(item or "").strip()}

    req_stripped = strip_preview_domain(requested, domain=dom)
    if req_stripped and is_preview_subdomain(req_stripped, domain=dom):
        if req_stripped not in taken:
            return req_stripped
        # Collision on an already-coded subdomain: preserve the <name> part and roll a fresh code.
        name_part = req_stripped[2:].rsplit("-", 1)[0]
    else:
        raw_name = req_stripped
        if raw_name.startswith("p-"):
            raw_name = raw_name[2:]
        if not raw_name:
            raw_name = re.sub(r"-clone$", "", str(fallback_slug or "").strip().lower())
        name_part = slugify_preview_label(raw_name, max_len=24, domain=dom)

    if not name_part:
        fallback_clean = re.sub(r"-clone$", "", str(fallback_slug or "").strip().lower())
        name_part = slugify_preview_label(fallback_clean, max_len=24, domain=dom) or "app"

    for _ in range(64):
        candidate = f"p-{name_part}-{generate_preview_code(code_length)}"
        if candidate not in taken and is_preview_subdomain(candidate, domain=dom):
            return candidate
    raise RuntimeError(f"Unable to allocate unique preview subdomain for '{name_part}'")


def validate_preview_port(port: Any, *, blocked_ports: Iterable[int] = ()) -> int:
    if isinstance(port, bool) or not isinstance(port, int):
        raise ValueError(f"Preview port must be an integer, got {port!r}")
    lo, hi = get_preview_port_bounds()
    if not (lo <= port <= hi):
        raise ValueError(f"Preview port {port} must be within {lo}-{hi}")
    reserved = get_reserved_control_ports(include_ai_gateways=True)
    router_port = get_preview_router_port()
    blocked = reserved | {router_port} | {int(p) for p in blocked_ports if isinstance(p, int) and not isinstance(p, bool)}
    if port in blocked:
        raise ValueError(f"Preview port {port} is reserved or already owned by another service")
    return port


def _parse_routes_payload(raw_data: Any, domain: str) -> dict[str, dict[str, Any]]:
    if not isinstance(raw_data, dict):
        return {}
    raw_routes = raw_data.get("routes")
    if not isinstance(raw_routes, dict):
        return {}
    lo, hi = get_preview_port_bounds()
    reserved = get_reserved_control_ports(include_ai_gateways=True) | {get_preview_router_port()}
    out: dict[str, dict[str, Any]] = {}
    for raw_host, entry in raw_routes.items():
        host = str(raw_host or "").strip().lower().strip(".")
        if not is_preview_hostname(host, domain=domain):
            continue
        if isinstance(entry, int) and not isinstance(entry, bool):
            entry_obj: dict[str, Any] = {"port": entry}
        elif isinstance(entry, dict):
            entry_obj = entry
        else:
            continue
        port = entry_obj.get("port")
        if isinstance(port, bool) or not isinstance(port, int):
            continue
        if not (lo <= port <= hi) or port in reserved:
            continue
        sub = strip_preview_domain(host, domain=domain)
        out[host] = {
            "subdomain": sub,
            "hostname": host,
            "port": port,
            "mission_id": str(entry_obj.get("mission_id") or "").strip(),
            "updated_at": str(entry_obj.get("updated_at") or "").strip(),
        }
    return out


def load_preview_routes(routes_path: Path | None = None, *, domain: str = "") -> dict[str, dict[str, Any]]:
    """Load validated preview routes fail-closed (returns `{}` if missing, unreadable, or corrupt)."""
    path = get_preview_routes_file(routes_path)
    dom = (domain or get_preview_domain()).strip().lower().strip(".")
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return _parse_routes_payload(data, dom)


def _write_routes_atomic(path: Path, routes: dict[str, dict[str, Any]], domain: str) -> None:
    payload = {
        "version": 1,
        "domain": domain,
        "updated_at": _utc_now_iso(),
        "routes": {
            host: {
                "subdomain": entry["subdomain"],
                "port": int(entry["port"]),
                "mission_id": entry.get("mission_id") or "",
                "updated_at": entry.get("updated_at") or _utc_now_iso(),
            }
            for host, entry in sorted(routes.items())
        },
    }
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def upsert_preview_route(
    routes_path: Path | None,
    *,
    subdomain: str,
    port: int,
    mission_id: str,
    blocked_ports: Iterable[int] = (),
    domain: str = "",
) -> tuple[dict[str, Any], str, list[str]]:
    """Atomically add or update a preview route with ownership & port validation.

    Returns `(entry, action, removed_hostnames)` where `action` is one of
    `'preview_route_added'`, `'preview_route_updated'`, or `'preview_route_unchanged'`.
    """
    dom = (domain or get_preview_domain()).strip().lower().strip(".")
    sub = strip_preview_domain(subdomain, domain=dom)
    if not is_preview_subdomain(sub, domain=dom):
        raise ValueError(
            f"Invalid preview subdomain '{subdomain}'. Expected 'p-<name>-<code>' (lowercase letters, digits, hyphens)."
        )
    mid = str(mission_id or "").strip()
    if not mid:
        raise ValueError("mission_id is required to register a preview route")
    valid_port = validate_preview_port(port, blocked_ports=blocked_ports)
    hostname = f"{sub}.{dom}"

    path = get_preview_routes_file(routes_path)
    parent_existed = path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not parent_existed:
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass

    lock_path = path.with_name(f"{path.name}.lock")
    lock_fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        routes = load_preview_routes(path, domain=dom)

        existing = routes.get(hostname)
        if existing and existing.get("mission_id") and existing["mission_id"] != mid:
            raise ValueError(
                f"Preview hostname '{hostname}' is already owned by mission '{existing['mission_id']}'."
            )

        for other_host, other_entry in routes.items():
            if other_host == hostname:
                continue
            if int(other_entry["port"]) == valid_port and other_entry.get("mission_id") != mid:
                raise ValueError(
                    f"Preview port {valid_port} is already routed to '{other_host}'."
                )

        removed: list[str] = [
            h for h, e in list(routes.items())
            if h != hostname and e.get("mission_id") == mid
        ]
        for old_host in removed:
            routes.pop(old_host, None)

        if existing is None:
            action = "preview_route_added"
        elif int(existing["port"]) == valid_port and existing.get("mission_id") == mid and not removed:
            action = "preview_route_unchanged"
        else:
            action = "preview_route_updated"

        entry = {
            "subdomain": sub,
            "hostname": hostname,
            "port": valid_port,
            "mission_id": mid,
            "updated_at": _utc_now_iso() if action != "preview_route_unchanged" else (existing.get("updated_at") or _utc_now_iso()),
        }
        if action != "preview_route_unchanged" or not path.is_file():
            routes[hostname] = entry
            _write_routes_atomic(path, routes, dom)
        return entry, action, removed
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def probe_preview_router(port: int | None = None, *, timeout_seconds: float = 1.5) -> tuple[bool, str]:
    """Check whether the local Wildcard Preview Router is listening and healthy on loopback."""
    target_port = get_preview_router_port() if port is None else int(port)
    url = f"http://127.0.0.1:{target_port}{PREVIEW_ROUTER_HEALTH_PATH}"
    req = urllib.request.Request(
        url,
        headers={
            "Host": f"127.0.0.1:{target_port}",
            "User-Agent": "SoftwareFactory-PreviewRouterProbe/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            status = int(getattr(resp, "status", 0) or 0)
            body = resp.read(2048).decode("utf-8", errors="replace")
            if status == 200:
                try:
                    data = json.loads(body)
                    if isinstance(data, dict) and data.get("ok") is True:
                        return True, f"ok (routes={int(data.get('routes') or 0)})"
                except ValueError:
                    pass
                return True, "ok"
            return False, f"HTTP {status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:120]}"
