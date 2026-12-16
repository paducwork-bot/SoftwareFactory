"""Shared SSRF policy and safe HTTP opener for SoftwareFactory.

Separates two distinct outbound trust classes:
  1. Public Internet HTTP (`allow_loopback=False`): blocks loopback, private LAN,
     CGNAT/Tailscale (`100.64.0.0/10`), link-local, cloud metadata, multicast,
     unspecified, and reserved IPv4/IPv6 addresses after DNS resolution.
  2. Explicit Local Loopback AI Providers (`allow_loopback=True`, e.g. Ollama / 9router):
     permits loopback targets while still blocking cloud metadata, non-loopback private IPs,
     and reserved SoftwareFactory / Chrome CDP / DB control ports.

Redirects are rejected by default (`max_redirects=0`) or re-validated per hop without
forwarding credentials across origins.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

BLOCKED_METADATA_HOSTS: frozenset[str] = frozenset({
    "169.254.169.254",
    "metadata.google.internal",
    "metadata.goog",
    "100.100.100.200",
    "fd00:ec2::254",
})

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})

# Reserved local ports that outbound clients and preview proxy must never target by default
CHROME_CDP_PORT_RANGE = range(9220, 9300)
CLOUDFLARED_METRICS_PORT_RANGE = range(20240, 20250)


def get_reserved_control_ports(*, include_ai_gateways: bool = False) -> set[int]:
    """Return loopback ports reserved for SoftwareFactory control plane, Chrome CDP, DB, and infra."""
    ports: set[int] = {
        3456,   # Dashboard
        3457,   # Isolated Preview listener
        3458,   # Wildcard Preview Router
        4200,   # Prefect control plane
        5432,   # PostgreSQL
        59672,  # Auxiliary local Postgres
    }
    for env_key in ("SF_DASHBOARD_PORT", "SF_PREVIEW_PORT", "SF_PREVIEW_ROUTER_PORT"):
        try:
            p = int(os.environ.get(env_key) or 0)
            if 1024 <= p <= 65535:
                ports.add(p)
        except (TypeError, ValueError):
            pass
    ports.update(CHROME_CDP_PORT_RANGE)
    ports.update(CLOUDFLARED_METRICS_PORT_RANGE)
    if include_ai_gateways:
        ports.update({11434, 20128})
    return ports


def _unwrap_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    return mapped if mapped is not None else ip_obj


def is_ip_blocked(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_loopback: bool = False,
) -> tuple[bool, str]:
    """Return `(blocked, reason)` for a resolved IPv4/IPv6 address."""
    ip = _unwrap_ip(ip_obj)
    if ip.is_link_local:
        return True, f"link-local/metadata IP ({ip})"
    if ip.is_unspecified:
        return True, f"unspecified IP ({ip})"
    if ip.is_multicast:
        return True, f"multicast IP ({ip})"
    if ip.is_loopback:
        if allow_loopback:
            return False, ""
        return True, f"loopback IP ({ip})"
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
        return True, f"shared/Tailscale CGNAT IP ({ip})"
    if ip.is_private or ip.is_reserved:
        return True, f"private/reserved IP ({ip})"
    return False, ""


def _resolve_host_ips(host: str, port: int) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve host to all IPv4/IPv6 addresses (returns literal directly if host is an IP)."""
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Không phân giải được DNS cho host '{host}': {exc}") from exc
    ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        if raw_ip in seen:
            continue
        seen.add(raw_ip)
        try:
            ips.append(ipaddress.ip_address(raw_ip))
        except ValueError:
            continue
    if not ips:
        raise ValueError(f"Host '{host}' không trả về địa chỉ IP hợp lệ")
    return ips


def validate_outbound_url(
    raw_url: str | None,
    *,
    allow_loopback: bool = False,
    resolve_dns: bool = True,
    block_reserved_ports: bool = True,
    allowed_loopback_ports: set[int] | None = None,
) -> tuple[str, list[str]]:
    """Validate URL scheme, host, port, and resolved IPs against SSRF policy.

    Returns `(normalized_url, resolved_ip_strings)`.
    Raises `ValueError` on any policy violation.
    """
    url = str(raw_url or "").strip()
    if not url:
        raise ValueError("URL không được để trống")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("URL chỉ hỗ trợ giao thức http:// hoặc https://")
    if not parsed.netloc:
        raise ValueError("URL thiếu hostname hợp lệ")
    if parsed.username or parsed.password:
        raise ValueError("URL không được chứa thông tin xác thực nhúng (user:pass@)")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("URL thiếu hostname hợp lệ")
    if host in BLOCKED_METADATA_HOSTS:
        raise ValueError(f"URL không được trỏ tới cloud metadata host ({host})")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise ValueError(f"Port URL không hợp lệ: {exc}") from exc
    if port < 1 or port > 65535:
        raise ValueError(f"Port URL nằm ngoài phạm vi hợp lệ ({port})")

    # Literal IP fast check (even when resolve_dns=False for config validation)
    literal_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    is_loopback_host = host in _LOOPBACK_HOSTS or host.endswith(".localhost") or (
        literal_ip is not None and _unwrap_ip(literal_ip).is_loopback
    )
    if not allow_loopback and (is_loopback_host or host.endswith(".local")):
        raise ValueError(f"URL không được trỏ tới địa chỉ nội bộ/loopback ({host})")

    if literal_ip is not None:
        blocked, reason = is_ip_blocked(literal_ip, allow_loopback=allow_loopback)
        if blocked:
            raise ValueError(f"URL bị chặn bởi chính sách SSRF: {reason}")

    resolved_ips: list[str] = []
    if resolve_dns:
        ips = _resolve_host_ips(host, port)
        for ip_obj in ips:
            blocked, reason = is_ip_blocked(ip_obj, allow_loopback=allow_loopback)
            if blocked:
                raise ValueError(f"URL '{host}' phân giải tới địa chỉ bị chặn ({reason})")
            if _unwrap_ip(ip_obj).is_loopback:
                is_loopback_host = True
            resolved_ips.append(str(ip_obj))
    elif literal_ip is not None:
        resolved_ips.append(str(literal_ip))

    if is_loopback_host:
        if allowed_loopback_ports is not None and port not in allowed_loopback_ports:
            raise ValueError(f"Port loopback {port} không nằm trong allowlist được cấp phép")
        if block_reserved_ports and port in get_reserved_control_ports():
            raise ValueError(f"Port nội bộ {port} thuộc dịch vụ hệ thống bị chặn (Dashboard/CDP/DB/Prefect)")

    return url, resolved_ips


class _PolicyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler that either blocks all 3xx or re-validates every hop against SSRF policy."""

    def __init__(
        self,
        *,
        allow_loopback: bool = False,
        max_redirects: int = 0,
        block_reserved_ports: bool = True,
        allowed_loopback_ports: set[int] | None = None,
    ) -> None:
        super().__init__()
        self._allow_loopback = allow_loopback
        self._max_redirects = max(0, int(max_redirects))
        self._block_reserved_ports = block_reserved_ports
        self._allowed_loopback_ports = allowed_loopback_ports

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if self._max_redirects <= 0:
            raise urllib.error.HTTPError(
                req.full_url,
                code,
                f"Redirect blocked by SSRF policy ({code})",
                headers,
                fp,
            )
        hops = int(getattr(req, "_sf_redirect_hops", 0))
        if hops >= self._max_redirects:
            raise urllib.error.HTTPError(
                req.full_url,
                code,
                f"Too many redirects ({self._max_redirects})",
                headers,
                fp,
            )
        resolved_next = urllib.parse.urljoin(req.full_url, newurl)
        try:
            validate_outbound_url(
                resolved_next,
                allow_loopback=self._allow_loopback,
                resolve_dns=True,
                block_reserved_ports=self._block_reserved_ports,
                allowed_loopback_ports=self._allowed_loopback_ports,
            )
        except ValueError as exc:
            raise urllib.error.URLError(f"Redirect target blocked by SSRF policy: {exc}") from exc

        new_req = super().redirect_request(req, fp, code, msg, headers, resolved_next)
        if new_req is None:
            return None
        new_req._sf_redirect_hops = hops + 1  # type: ignore[attr-defined]
        old_u = urllib.parse.urlparse(req.full_url)
        new_u = urllib.parse.urlparse(resolved_next)
        if (old_u.scheme, old_u.netloc) != (new_u.scheme, new_u.netloc):
            for sensitive in ("Authorization", "Cookie", "X-Api-Key", "X-Auth-Token"):
                new_req.remove_header(sensitive)
        return new_req


def open_safe_url(
    req_or_url: urllib.request.Request | str,
    *,
    timeout: float = 10.0,
    allow_loopback: bool = False,
    max_redirects: int = 0,
    block_reserved_ports: bool = True,
    allowed_loopback_ports: set[int] | None = None,
    ssl_context: ssl.SSLContext | None = None,
    bypass_proxy_for_loopback: bool = True,
) -> Any:
    """Validate URL (DNS + IPv4/IPv6 + port) and open it using an SSRF-enforcing opener."""
    url = req_or_url.full_url if isinstance(req_or_url, urllib.request.Request) else str(req_or_url)
    validate_outbound_url(
        url,
        allow_loopback=allow_loopback,
        resolve_dns=True,
        block_reserved_ports=block_reserved_ports,
        allowed_loopback_ports=allowed_loopback_ports,
    )
    handlers: list[Any] = [
        _PolicyRedirectHandler(
            allow_loopback=allow_loopback,
            max_redirects=max_redirects,
            block_reserved_ports=block_reserved_ports,
            allowed_loopback_ports=allowed_loopback_ports,
        )
    ]
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if bypass_proxy_for_loopback and (host in _LOOPBACK_HOSTS or host.endswith(".localhost")):
        handlers.append(urllib.request.ProxyHandler({}))
    if ssl_context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=ssl_context))
    opener = urllib.request.build_opener(*handlers)
    return opener.open(req_or_url, timeout=timeout)
