"""Pluggable Long-Horizon Mission Playbooks & Key #1: Website Reverse Engineer (Phase 8).

Combines:
  - `morluto/rea` (`rea-agents` CLI/MCP on WD_BLACK): passive CDP observation, script/bundle
    analysis, HAR/scenario capture, stateful environment synthesis, visual screenshot diff,
    Reconstruction Obligation Ledger, and Reconstruction Coverage.
  - `perfectclone` (WD_BLACK): exact static HTML/CSS/font/asset reference snapshot (with
    iframe/real-app URL discovery).
  - `dittu` (WD_BLACK): rendered DOM component extraction & desktop/mobile visual baseline.
  - Clean-Room Commercial Multi-User Enforcer: guarantees ZERO outbound calls/hotlinks to
    the target website's real APIs or CDN in the generated production application.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import mission_flows, mission_schema
from .contracts import MISSION_ITERATION_BATCH
from .mission_blackbox_auth import (
    build_mission_auth_instructions,
    inspect_blackbox_login_readiness,
    is_auth_or_onboarding_url,
    run_mission_blackbox_login,
)

WD_BLACK_TOOLS_DIR = Path("/Volumes/WD_BLACK/System/Tools")
WD_BLACK_NODE24_BIN = Path("/Volumes/WD_BLACK/System/Environments/node24/bin/node")
WD_BLACK_PLAYWRIGHT_CACHE = Path("/Volumes/WD_BLACK/System/Caches/playwright")
WD_BLACK_VIDEO_POOL = Path("/Volumes/WD_BLACK/Documents/VideoContent")

REA_WRAPPER = WD_BLACK_TOOLS_DIR / "rea-run.sh"
PERFECTCLONE_WRAPPER = WD_BLACK_TOOLS_DIR / "perfectclone-run.sh"
DITTU_WRAPPER = WD_BLACK_TOOLS_DIR / "dittu-run.sh"

_WRAPPER_REPOS = {
    REA_WRAPPER: "morluto/rea",
    PERFECTCLONE_WRAPPER: "eshaangulati123/perfectclone",
    DITTU_WRAPPER: "manish-tamang/dittu",
}

_AUTH_HEAVY_DOMAINS: dict[str, dict[str, Any]] = {
    "tiktok.com": {
        "archetype": "social_video_feed",
        "recommended_profile": "shared",
        "needs_login": True,
        "needs_video_media": True,
        "notes": "TikTok yêu cầu phiên đăng nhập ổn định để xem đầy đủ For You, Following, Comment, DM, Creator Studio và chống chặn anti-bot.",
    },
    "douyin.com": {
        "archetype": "social_video_feed",
        "recommended_profile": "shared",
        "needs_login": True,
        "needs_video_media": True,
        "notes": "Douyin yêu cầu phiên Chrome đã đăng nhập để khảo sát luồng feed, tìm kiếm và hồ sơ.",
    },
    "youtube.com": {
        "archetype": "social_video_feed",
        "recommended_profile": "shared",
        "needs_login": False,
        "needs_video_media": True,
        "notes": "YouTube có thể xem công khai nhưng nên đăng nhập profile Chrome để khảo sát Subscriptions, Studio và History.",
    },
    "bilibili.com": {
        "archetype": "social_video_feed",
        "recommended_profile": "shared",
        "needs_login": True,
        "needs_video_media": True,
        "notes": "Bilibili cần đăng nhập để xem đầy đủ video HD, danmaku và luồng người dùng.",
    },
    "ieltsleague.app": {
        "archetype": "learning_platform",
        "recommended_profile": "shared",
        "needs_login": True,
        "needs_audio_media": True,
        "notes": "IELTS League yêu cầu phiên đăng nhập sau auth để chụp màn hình Practice, Battle, Friends, Shop và Rank.",
    },
    "x.com": {
        "archetype": "social_feed",
        "recommended_profile": "shared",
        "needs_login": True,
        "needs_video_media": True,
        "notes": "X/Twitter chặn hầu hết luồng feed/search khi chưa đăng nhập.",
    },
    "instagram.com": {
        "archetype": "social_video_feed",
        "recommended_profile": "shared",
        "needs_login": True,
        "needs_video_media": True,
        "notes": "Instagram yêu cầu phiên đăng nhập để xem Feed, Reels, Stories và DM.",
    },
}

_SOURCE_SCAN_EXTS = frozenset({
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".py", ".go", ".java", ".sql", ".html", ".css", ".scss",
    ".json", ".yaml", ".yml", ".env", ".toml", ".astro", ".vue", ".svelte",
})
_SCAN_SKIP_DIRS = frozenset({
    ".git", "node_modules", ".next", ".turbo", "dist", "build", "coverage",
    "__pycache__", ".venv", "venv", ".mission-artifacts", "project-os", "tests",
})


def _extract_host(url: str) -> str:
    try:
        parsed = urllib.parse.urlparse(url.strip())
        return (parsed.hostname or "").lower()
    except Exception:
        return ""


def _root_domain(host: str) -> str:
    parts = [p for p in (host or "").lower().split(".") if p]
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host.lower()


def validate_target_url(raw_url: str) -> str:
    """Validate and normalize a target website URL (HTTP/HTTPS only)."""
    s = str(raw_url or "").strip()
    if not s:
        raise ValueError("Target URL is required")
    if "://" not in s:
        s = "https://" + s
    parsed = urllib.parse.urlparse(s)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid target URL: {raw_url!r}")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError(f"Invalid hostname in target URL: {raw_url!r}")
    # Block cloud metadata / link-local ranges; allow localhost/127.0.0.1 for local app testing
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_link_local or ip.is_multicast or str(ip) == "169.254.169.254":
            raise ValueError(f"Refused unsafe target IP: {host}")
    except ValueError as exc:
        if "Refused unsafe" in str(exc):
            raise
    return parsed.geturl()


def slugify_mission_project(url: str, title: str = "") -> str:
    """Derive a clean SoftwareFactory project slug under `projects/products/`."""
    host = _extract_host(url)
    base = host.removeprefix("www.").split(".")[0] if host else ""
    if not base:
        base = re.sub(r"[^a-z0-9]+", "-", (title or "mission-clone").lower()).strip("-")
    clean = re.sub(r"[^a-z0-9-]+", "-", base.lower()).strip("-")
    if not clean:
        clean = "web-clone"
    return f"{clean[:28]}-clone"


def _chrome_library():
    # Resolve trusted factory code independently of the mission workspace.
    root = Path(__file__).resolve().parents[2]
    for path in (root / "scripts", root / "shared/libs/chrome-manager"):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
    import chrome_session
    return chrome_session


def mission_profile_port(sf_root: Path, profile: str, fallback: int) -> tuple[int, bool]:
    manager = _chrome_library().cp
    meta = manager.parse_chrome_profiles_manifest(sf_root)["profiles"].get(profile) or {}
    live = manager.live_profile_port(sf_root, profile)
    return int(live or meta.get("debug_port") or fallback), bool(live)


def mission_capture_lease(sf_root: Path, profile: str, port: int):
    from contextlib import nullcontext
    library = _chrome_library()
    if not library.cp.parse_chrome_profiles_manifest(sf_root)["profiles"]:
        # Standalone fixtures supply a disposable debugger. Missing production config fails closed.
        return nullcontext(None if sf_root.resolve() == Path(__file__).resolve().parents[2] else port)
    return library.borrow_live_profile(sf_root, profile)


_TOOLCHAIN_CACHE_LOCK = __import__("threading").Lock()
_TOOLCHAIN_CACHE: dict[tuple, tuple[float, dict[str, Any]]] = {}
_TOOLCHAIN_CACHE_TTL_SECONDS = 300.0


def inspect_toolchain_status(sf_root: Path, *, force: bool = False, blocked: dict[str, str] | None = None) -> dict[str, Any]:
    """Check managed WD_BLACK reverse-engineering toolchain readiness (cached 5m)."""
    cache_key = (str(sf_root), tuple(path for path, name in _WRAPPER_REPOS.items() if blocked is None or name in blocked))
    now_m = __import__("time").monotonic()
    if not force:
        with _TOOLCHAIN_CACHE_LOCK:
            hit = _TOOLCHAIN_CACHE.get(cache_key)
            if hit and (now_m - hit[0]) < _TOOLCHAIN_CACHE_TTL_SECONDS:
                return hit[1]

    def _probe(path: Path) -> dict[str, Any]:
        # Reading a dashboard must never execute a third-party wrapper.
        exists = path.is_file() and os.access(path, os.X_OK)
        denied = blocked is None or _WRAPPER_REPOS[path] in blocked
        return {"installed": exists, "path": str(path), "version": "", "blocked": denied}

    pw_browsers: list[str] = []
    if WD_BLACK_PLAYWRIGHT_CACHE.is_dir():
        pw_browsers = sorted(
            p.name
            for p in WD_BLACK_PLAYWRIGHT_CACHE.iterdir()
            if p.is_dir() and p.name.startswith("chromium")
        )

    chrome_profiles: list[dict[str, Any]] = []
    default_chrome_profile = "shared"
    try:
        manifest = _chrome_library().cp.parse_chrome_profiles_manifest(sf_root)
        default_chrome_profile = str(manifest.get("default_profile") or "shared").strip() or "shared"
        for name, cfg in (manifest.get("profiles") or {}).items():
            chrome_profiles.append({
                "name": name,
                "debug_port": cfg.get("debug_port"),
                "scope": cfg.get("scope", "shared"),
                "description": cfg.get("description", ""),
            })
    except Exception:
        pass

    rea_info = _probe(REA_WRAPPER)
    pc_info = _probe(PERFECTCLONE_WRAPPER)
    dittu_info = _probe(DITTU_WRAPPER)
    bb_info = inspect_blackbox_login_readiness(sf_root)

    out = {
        "wd_black_tools_dir": str(WD_BLACK_TOOLS_DIR),
        "node24_ready": WD_BLACK_NODE24_BIN.is_file(),
        "playwright_browsers": pw_browsers,
        "default_chrome_profile": default_chrome_profile,
        "chrome_profiles": chrome_profiles,
        "blackbox_login": bb_info,
        "tools": {
            "rea": rea_info,
            "perfectclone": pc_info,
            "dittu": dittu_info,
            "blackbox_login": bb_info,
        },
        "all_core_ready": bool(
            all(t["installed"] and not t.get("blocked") for t in (rea_info, pc_info, dittu_info))
        ),
    }
    with _TOOLCHAIN_CACHE_LOCK:
        _TOOLCHAIN_CACHE[cache_key] = (__import__("time").monotonic(), out)
    return out


def scan_local_factory_assets(sf_root: Path) -> dict[str, Any]:
    """Inventory reusable media, templates & synthetic capabilities already on WD_BLACK."""
    video_files: list[str] = []
    audio_files: list[str] = []
    if WD_BLACK_VIDEO_POOL.is_dir():
        for root, _, files in os.walk(WD_BLACK_VIDEO_POOL):
            for fn in files:
                low = fn.lower()
                fp = str(Path(root) / fn)
                if low.endswith((".mp4", ".mov", ".webm", ".mkv")):
                    video_files.append(fp)
                elif low.endswith((".mp3", ".wav", ".m4a", ".ogg")):
                    audio_files.append(fp)
                if len(video_files) + len(audio_files) >= 50:
                    break
            if len(video_files) + len(audio_files) >= 50:
                break

    templates_dir = sf_root / "shared" / "templates"
    templates = (
        sorted(p.name for p in templates_dir.iterdir() if p.is_dir() and not p.name.startswith("."))
        if templates_dir.is_dir()
        else []
    )
    ffmpeg_available = False
    if WD_BLACK_PLAYWRIGHT_CACHE.is_dir():
        ffmpeg_available = any(
            p.name.startswith("ffmpeg") for p in WD_BLACK_PLAYWRIGHT_CACHE.iterdir()
        )

    return {
        "video_pool_dir": str(WD_BLACK_VIDEO_POOL),
        "video_files_count": len(video_files),
        "video_samples": video_files[:5],
        "audio_files_count": len(audio_files),
        "audio_samples": audio_files[:5],
        "ffmpeg_synthetic_media_ready": ffmpeg_available,
        "templates": templates,
        "auto_synthesizable": [
            "multi_user_accounts_and_rbac",
            "relational_db_schema_and_migrations",
            "synthetic_posts_comments_likes_follows",
            "svg_canvas_placeholder_images_and_avatars",
            "local_seeded_video_and_audio_streams",
            "self_hosted_rest_and_realtime_apis",
        ],
    }


def _default_http_probe(url: str, timeout: float = 8.0) -> dict[str, Any]:
    """Lightweight passive HTTP fetch for Preflight Recon (never executes target JS)."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            status = int(getattr(resp, "status", 200))
            content_type = str(resp.headers.get("Content-Type") or "")
            raw = resp.read(200_000).decode("utf-8", errors="replace")
            return {
                "ok": True,
                "status_code": status,
                "final_url": final_url,
                "content_type": content_type,
                "html": raw,
                "error": "",
            }
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read(50_000).decode("utf-8", errors="replace")
        except Exception:
            pass
        return {
            "ok": False,
            "status_code": int(exc.code),
            "final_url": str(exc.geturl() or url),
            "content_type": str(exc.headers.get("Content-Type") or ""),
            "html": body,
            "error": f"HTTP {exc.code}",
        }
    except Exception as exc:
        return {
            "ok": False,
            "status_code": 0,
            "final_url": url,
            "content_type": "",
            "html": "",
            "error": str(exc)[:240],
        }


def _detect_embedded_app_iframe(html: str, base_url: str) -> str:
    """Detect wrapper/demo pages that embed the real web app in a primary iframe (Upstart lesson)."""
    if not html:
        return ""
    for m in re.finditer(r"<iframe\b[^>]*\bsrc\s*=\s*['\"]([^'\"]+)['\"][^>]*>", html, re.I):
        src = m.group(1).strip()
        if not src or src.startswith(("about:", "javascript:", "data:")):
            continue
        low = src.lower()
        if any(skip in low for skip in ("googletagmanager", "doubleclick", "recaptcha", "hcaptcha", "stripe.com", "youtube.com/embed")):
            continue
        resolved = urllib.parse.urljoin(base_url, src)
        if _extract_host(resolved) and _extract_host(resolved) != _extract_host(base_url):
            return resolved
    return ""


def _infer_archetype(url: str, html: str) -> tuple[str, dict[str, Any]]:
    host = _extract_host(url)
    rdom = _root_domain(host)
    if rdom in _AUTH_HEAVY_DOMAINS:
        return _AUTH_HEAVY_DOMAINS[rdom]["archetype"], dict(_AUTH_HEAVY_DOMAINS[rdom])

    low_html = (html or "").lower()
    if any(k in low_html for k in ("lightweight-charts", "tradingview", "candlestick", "xauusd", "ohlcv", "orderbook", "forex")):
        return "trading_terminal", {}
    if any(k in low_html for k in ("<video", "hls.js", "video-player", "reels", "shorts", "foryou")):
        return "social_video_feed", {"needs_video_media": True}
    if any(k in low_html for k in ("add to cart", "checkout", "product-price", "shopify", "woocommerce")):
        return "ecommerce_marketplace", {}
    if any(k in low_html for k in ("ielts", "practice", "leaderboard", "quiz", "flashcard", "course")):
        return "learning_platform", {}
    if any(k in low_html for k in ("dashboard", "workspace", "kanban", "analytics", "billing")):
        return "saas_dashboard", {}
    return "content_web_app", {}


def run_website_preflight(
    *,
    target_url: str,
    sf_root: Path,
    blocked: dict[str, str] | None = None,
    chrome_profile: str = "",
    http_probe: Callable[[str], dict[str, Any]] | None = None,
    auto_blackbox_login: bool = False,
    blackbox_auth_config: dict[str, Any] | None = None,
    blackbox_login_runner: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run automated Website Preflight Recon (+ optional Blackbox Auto-Login) to minimize human blockers."""
    normalized = validate_target_url(target_url)
    probe_fn = http_probe or _default_http_probe
    probe = probe_fn(normalized)

    final_url = probe.get("final_url") or normalized
    html = str(probe.get("html") or "")
    status_code = int(probe.get("status_code") or 0)
    iframe_url = _detect_embedded_app_iframe(html, final_url)
    resolved_url = iframe_url or final_url

    title_m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    page_title = re.sub(r"\s+", " ", title_m.group(1)).strip()[:120] if title_m else _extract_host(resolved_url)

    archetype, domain_hints = _infer_archetype(resolved_url, html)
    toolchain = inspect_toolchain_status(sf_root, blocked=blocked)
    local_assets = scan_local_factory_assets(sf_root)

    # Detect auth / anti-bot / captcha requirements
    low_html = html.lower()
    low_final = final_url.lower()
    auth_redirect = any(p in low_final for p in ("/login", "/signin", "/auth", "/accounts/login"))
    login_signals = (
        bool(domain_hints.get("needs_login"))
        or status_code in (401, 403)
        or auth_redirect
        or ("sign in" in low_html and "password" in low_html and len(html) < 40_000)
    )
    captcha_signals = any(
        sig in low_html
        for sig in ("captcha", "verify you are human", "cf-turnstile", "arkoselabs", "ttwid", "verify-bar")
    )

    # Pick designated centralized Chrome profile:
    # 1. Domain-specific profile hint (e.g. shared for tiktok/facebook)
    # 2. Factory `default_profile` (currently `shared` — unified across all projects)
    # 3. Configured signed-in Gmail Chrome profile (`shared/credentials/web-qa-mail.json` -> chrome_gmail_profile)
    # 4. Fallback `web-qa` -> `shared` -> first available
    available_profiles = {p["name"]: p for p in toolchain.get("chrome_profiles") or []}
    default_factory_profile = str(toolchain.get("default_chrome_profile") or "").strip()
    bb_tool_meta = (toolchain.get("tools") or {}).get("blackbox_login") or {}
    signed_gmail_profile = str(bb_tool_meta.get("chrome_gmail_profile") or "").strip()
    chosen_profile = chrome_profile.strip() if chrome_profile else ""
    if not chosen_profile or chosen_profile == "auto":
        pref = str(domain_hints.get("recommended_profile") or "")
        if pref and pref in available_profiles:
            chosen_profile = pref
        elif default_factory_profile and default_factory_profile in available_profiles:
            chosen_profile = default_factory_profile
        elif signed_gmail_profile and signed_gmail_profile in available_profiles:
            chosen_profile = signed_gmail_profile
        elif not pref and "web-qa" in available_profiles:
            chosen_profile = "web-qa"
        elif "shared" in available_profiles:
            chosen_profile = "shared"
        else:
            chosen_profile = pref or next(iter(available_profiles.keys()), default_factory_profile or "shared")
    profile_info = available_profiles.get(chosen_profile, {"name": chosen_profile, "debug_port": 9222})

    cdp_port, cdp_live = mission_profile_port(sf_root, chosen_profile, int(profile_info.get("debug_port") or 9222))

    resource_requests: list[dict[str, Any]] = []
    bb_cfg = dict(blackbox_auth_config or {})
    explicit_auth_requested = bool(
        str(bb_cfg.get("blackbox_auth_provider") or "auto").lower() == "google"
        or bb_cfg.get("blackbox_email")
        or bb_cfg.get("blackbox_credentials_in_vault")
        or bb_cfg.get("force_blackbox_login")
    )
    needs_auth_flow = bool(login_signals or captcha_signals or explicit_auth_requested)
    bb_result: dict[str, Any] | None = None

    # 1. Automated Black-Box Login or Chrome Profile Login Resource Request
    if needs_auth_flow:
        reasons = []
        if domain_hints.get("notes"):
            reasons.append(domain_hints["notes"])
        if status_code in (401, 403):
            reasons.append(f"HTTP {status_code} khi truy cập ẩn danh.")
        if auth_redirect:
            reasons.append(f"Trang tự chuyển hướng sang màn đăng nhập ({final_url}).")
        if captcha_signals:
            reasons.append("Phát hiện tín hiệu anti-bot/CAPTCHA ở lần tải đầu.")

        if auto_blackbox_login:
            runner = blackbox_login_runner or run_mission_blackbox_login
            bb_result = runner(
                target_url=resolved_url,
                sf_root=sf_root,
                chrome_profile=chosen_profile,
                auth_provider=str(bb_cfg.get("blackbox_auth_provider") or "auto"),
                gmail_account=str(bb_cfg.get("blackbox_gmail_account") or "").strip() or None,
                mail_source=str(bb_cfg.get("blackbox_mail_source") or "auto"),
                email=str(bb_cfg.get("blackbox_email") or "").strip() or None,
                auto_register=bool(bb_cfg.get("blackbox_auto_register", True)),
                auto_onboarding=bool(bb_cfg.get("blackbox_auto_onboarding", True)),
                onboarding_profile=bb_cfg.get("blackbox_onboarding_profile") if isinstance(bb_cfg.get("blackbox_onboarding_profile"), dict) else None,
                require_auth=bool(login_signals or explicit_auth_requested),
                keep_open=bool(bb_cfg.get("blackbox_keep_open", True)),
            )
            if bb_result.get("ok"):
                bb_live_url = str(bb_result.get("final_url") or "").strip()
                if bb_live_url.startswith(("http://", "https://")) and not is_auth_or_onboarding_url(bb_live_url):
                    resolved_url = bb_live_url
                method = str(bb_result.get("auth_method") or bb_result.get("auth_outcome") or "blackbox")
                acct_em = str(bb_result.get("account_email") or "").strip()
                used_prof = str(bb_result.get("chrome_profile") or chosen_profile)
                chosen_profile = used_prof
                cdp_port, verified = mission_profile_port(sf_root, chosen_profile, cdp_port)
                cdp_live = verified or bool(bb_result.get("live_tab_ready"))
                if bb_result.get("auth_outcome") == "public_no_auth_needed":
                    sat_from = f"Blackbox Live Recon ({used_prof} · trang công khai không khóa đăng nhập)"
                    desc = "Blackbox Chrome đã kiểm tra DOM thật và xác nhận trang công khai, mở sẵn tab sống cho REA."
                else:
                    ob_steps = int(bb_result.get("onboarding_steps_completed") or 0)
                    ob_tag = f" + auto-onboarding ({ob_steps} bước)" if ob_steps > 0 else ""
                    sat_from = (
                        f"Blackbox Auto-Login ({method}{ob_tag} · profile {used_prof}"
                        + (f" · {acct_em}" if acct_em else "")
                        + ")"
                    )
                    desc = (
                        f"Luồng Blackbox Login đã tự động xác thực thành công ({method}{ob_tag}) trên Chrome `{used_prof}`"
                        + (" và giữ phiên bền vững sau F5." if bb_result.get("reload_persisted") else ".")
                    )
                resource_requests.append({
                    "kind": "chrome_login",
                    "severity": "blocking",
                    "title": f"Đăng nhập tự động Blackbox trên Chrome `{used_prof}` cho {_extract_host(resolved_url)}",
                    "description": desc,
                    "instructions": "Đã tự động hoàn tất 100% không cần thao tác người dùng.",
                    "chrome_profile": used_prof,
                    "target_url": resolved_url,
                    "auto_satisfied_from": sat_from,
                    "status": "auto_satisfied",
                })
            else:
                bb_err = str(bb_result.get("error") or "").strip()
                bb_blockers = list(bb_result.get("blockers") or [])
                req_kind = str(bb_result.get("blocker_kind") or ("captcha_handoff" if captcha_signals and not login_signals else "chrome_login"))
                if bb_err:
                    reasons.append(f"Blackbox Auto-Login dừng sạch: {bb_err}")
                resource_requests.append({
                    "kind": req_kind,
                    "severity": "blocking",
                    "title": f"Đăng nhập sẵn trên Chrome Profile `{chosen_profile}` cho {_extract_host(resolved_url)}",
                    "description": " ".join(reasons) or "Blackbox Auto-Login gặp cổng cần xác minh bổ sung để REA & Playwright khảo sát đầy đủ.",
                    "instructions": build_mission_auth_instructions(
                        chrome_profile=chosen_profile,
                        cdp_port=cdp_port,
                        target_url=resolved_url,
                        blockers=bb_blockers,
                    ),
                    "chrome_profile": chosen_profile,
                    "target_url": resolved_url,
                    "auto_satisfied_from": "",
                    "status": "pending",
                })
        else:
            resource_requests.append({
                "kind": "captcha_handoff" if captcha_signals and not login_signals else "chrome_login",
                "severity": "blocking",
                "title": f"Đăng nhập sẵn trên Chrome Profile `{chosen_profile}` cho {_extract_host(resolved_url)}",
                "description": " ".join(reasons) or "Trang mục tiêu yêu cầu phiên đăng nhập để REA & Playwright khảo sát đầy đủ các màn hình bên trong.",
                "instructions": build_mission_auth_instructions(
                    chrome_profile=chosen_profile,
                    cdp_port=cdp_port,
                    target_url=resolved_url,
                    blockers=[{"code": "captcha_preflight"}] if captcha_signals else None,
                ),
                "chrome_profile": chosen_profile,
                "target_url": resolved_url,
                "auto_satisfied_from": "",
                "status": "pending",
            })

    # 2. Heavy Media / Video / Voice Pool check (auto-satisfy from SoftwareFactory WD_BLACK!)
    if domain_hints.get("needs_video_media") or domain_hints.get("needs_audio_media"):
        has_local_media = (
            local_assets["video_files_count"] > 0
            or local_assets["audio_files_count"] > 0
            or local_assets["ffmpeg_synthetic_media_ready"]
        )
        if has_local_media:
            src_desc = (
                f"WD_BLACK VideoContent ({local_assets['video_files_count']} video, "
                f"{local_assets['audio_files_count']} audio)"
                if (local_assets["video_files_count"] or local_assets["audio_files_count"])
                else "WD_BLACK Playwright FFmpeg synthetic video/audio generator"
            )
            resource_requests.append({
                "kind": "sample_media",
                "severity": "optional",
                "title": "Nguồn video / audio mẫu cho dữ liệu seed clean-room",
                "description": "Tự động đáp ứng từ tài nguyên sẵn có trong SoftwareFactory trên WD_BLACK (không cần người dùng cung cấp thêm).",
                "instructions": "Tự động sinh & dùng nguồn media nội bộ trên WD_BLACK.",
                "chrome_profile": "",
                "target_url": "",
                "auto_satisfied_from": src_desc,
                "status": "auto_satisfied",
            })
        else:
            resource_requests.append({
                "kind": "sample_media",
                "severity": "optional",
                "title": "Tùy chọn bổ sung 3–5 video/voice mẫu (không bắt buộc)",
                "description": "Hệ thống có thể tự tạo placeholder/canvas media, nhưng thêm vài clip vào /Volumes/WD_BLACK/Documents/VideoContent sẽ giúp feed chân thật hơn.",
                "instructions": "Có thể bỏ qua (Dismiss) để agent tự sinh media tổng hợp.",
                "chrome_profile": "",
                "target_url": "",
                "auto_satisfied_from": "",
                "status": "pending",
            })

    # 3. Auto-satisfied notice for synthetic data / DB / users
    resource_requests.append({
        "kind": "external_asset",
        "severity": "optional",
        "title": "Dữ liệu multi-user, DB schema, bài đăng, avatar & API clean-room",
        "description": "Tổ chức AI tự thiết kế & tự sinh 100% (tuyệt đối không gọi API của web gốc).",
        "instructions": "Không cần thao tác từ người dùng.",
        "chrome_profile": "",
        "target_url": "",
        "auto_satisfied_from": "SoftwareFactory Clean-Room Synthetic Generator + SQLite/Postgres Templates",
        "status": "auto_satisfied",
    })

    blocking_count = sum(
        1 for r in resource_requests if r["severity"] == "blocking" and r["status"] == "pending"
    )

    return {
        "target_url": normalized,
        "final_url": final_url,
        "iframe_url": iframe_url,
        "resolved_url": resolved_url,
        "page_title": page_title,
        "http_status": status_code,
        "probe_ok": bool(probe.get("ok")),
        "probe_error": str(probe.get("error") or ""),
        "archetype": archetype,
        "login_required": bool(login_signals),
        "captcha_detected": bool(captcha_signals),
        "recommended_chrome_profile": chosen_profile,
        "chrome_debug_port": cdp_port,
        "chrome_cdp_live": cdp_live,
        "blackbox_login_ready": bool((toolchain.get("blackbox_login") or {}).get("installed")),
        "blackbox_login": bb_result,
        "toolchain": toolchain,
        "local_assets": local_assets,
        "resource_requests": resource_requests,
        "blocking_requests_count": blocking_count,
    }


def scan_clean_room_compliance(workspace_path: Path | str, target_url: str) -> dict[str, Any]:
    """Verify ZERO outbound API calls, hotlinks, or iframe pointers to the target website origin."""
    root = Path(workspace_path)
    host = _extract_host(target_url)
    rdom = _root_domain(host)
    forbidden_domains = {d for d in (host, rdom) if d and d not in ("localhost", "127.0.0.1")}
    # Add common sibling CDN/API domains for major platforms
    if rdom == "tiktok.com":
        forbidden_domains.update({"tiktokcdn.com", "tiktokv.com", "byteoversea.com", "ibytedtos.com"})
    elif rdom == "douyin.com":
        forbidden_domains.update({"douyinpic.com", "douyinvod.com", "bytedance.com"})
    elif rdom == "youtube.com":
        forbidden_domains.update({"googlevideo.com", "ytimg.com", "youtubei.googleapis.com"})

    if not root.is_dir() or not forbidden_domains:
        return {
            "passed": True,
            "target_domains": sorted(forbidden_domains),
            "files_scanned": 0,
            "violations": [],
        }

    pattern = re.compile(
        r"(?:https?:|wss?:|//)[A-Za-z0-9._-]*("
        + "|".join(re.escape(d) for d in sorted(forbidden_domains))
        + r")\b",
        re.I,
    )
    violations: list[dict[str, Any]] = []
    files_scanned = 0

    for cur_root, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _SCAN_SKIP_DIRS]
        for fn in files:
            p = Path(cur_root) / fn
            if p.suffix.lower() not in _SOURCE_SCAN_EXTS:
                continue
            if fn.lower() in ("readme.md", "package-lock.json", "pnpm-lock.yaml"):
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            files_scanned += 1
            for lineno, line in enumerate(text.splitlines(), start=1):
                if pattern.search(line):
                    rel = str(p.relative_to(root))
                    violations.append({
                        "file": rel,
                        "line": lineno,
                        "snippet": line.strip()[:180],
                    })
                    if len(violations) >= 50:
                        break
            if len(violations) >= 50:
                break

    return {
        "passed": len(violations) == 0,
        "target_domains": sorted(forbidden_domains),
        "files_scanned": files_scanned,
        "violations": violations,
    }


def build_initial_obligations(
    *,
    archetype: str,
    resolved_url: str,
    discovered_routes: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Seed the REA-backed Reconstruction Obligation Ledger for Key #1."""
    host = _extract_host(resolved_url) or "target"
    obligations: list[dict[str, Any]] = [
        {
            "obligation_key": "cleanroom:zero_origin_api",
            "category": "clean_room",
            "title": f"Tuyệt đối không gọi API/CDN gốc ({host}) — 100% self-hosted backend & assets",
            "source_evidence": "policy:clean_room_mandate",
            "status": "discovered",
        },
        {
            "obligation_key": "multiuser:auth_and_rbac",
            "category": "multi_user",
            "title": "Hệ thống tài khoản đa người dùng (đăng ký, đăng nhập, phiên, phân quyền, cô lập dữ liệu)",
            "source_evidence": "policy:commercial_multiuser",
            "status": "discovered",
        },
        {
            "obligation_key": "multiuser:persistent_db_and_seed",
            "category": "multi_user",
            "title": "Cơ sở dữ liệu bền vững + migration + bộ sinh dữ liệu seed đa người dùng thực tế",
            "source_evidence": "policy:commercial_multiuser",
            "status": "discovered",
        },
        {
            "obligation_key": "commercial:build_typecheck_health",
            "category": "commercial",
            "title": "Build production sạch (TypeScript/Lint/Model tests/Health endpoint/Error boundaries)",
            "source_evidence": "policy:commercial_readiness",
            "status": "discovered",
        },
        {
            "obligation_key": "ux:desktop_1440_pixel_parity",
            "category": "ux_visual",
            "title": "Đối chiếu UX/UI Desktop 1440px đạt ngưỡng >= 99% so với bản chụp gốc",
            "source_evidence": "dittu+rea:visual_baseline_1440",
            "status": "discovered",
        },
        {
            "obligation_key": "ux:mobile_390_pixel_parity",
            "category": "ux_visual",
            "title": "Đối chiếu UX/UI Mobile 390px đạt ngưỡng >= 99% so với bản chụp gốc",
            "source_evidence": "dittu+rea:visual_baseline_390",
            "status": "discovered",
        },
        {
            "obligation_key": "ux:interactive_menus_modals_parity",
            "category": "user_flow",
            "title": "Đối chiếu đầy đủ menu tương tác, popover (+/toolbar/chuột phải), hộp thoại modal, bộ lọc và phím tắt khớp web thật",
            "source_evidence": "rea:interactive_surface_map",
            "status": "discovered",
        },
        {
            "obligation_key": "ux:data_catalog_completeness",
            "category": "user_flow",
            "title": "Độ đầy đủ danh mục dữ liệu/sản phẩm/mã giao dịch, tìm kiếm đa bộ lọc và luồng tạo mới sát web thật",
            "source_evidence": "rea:catalog_depth_audit",
            "status": "discovered",
        },
        {
            "obligation_key": "commercial:live_preview_and_smoke",
            "category": "commercial",
            "title": "Production build thành công, khởi chạy server độc lập trên WD_BLACK và pass smoke check HTTP 200",
            "source_evidence": "policy:commercial_launch_gate",
            "status": "discovered",
        },
    ]

    archetype_packs: dict[str, list[tuple[str, str, str]]] = {
        "trading_terminal": [
            ("route:/", "route", "Workspace biểu đồ đa tab, đa khung thời gian, multi-chart grid và đồng bộ URL ?symbol="),
            ("flow:new_chart_and_symbol_picker", "user_flow", "Menu '+' tạo chart mới (Ctrl+Alt+T) / nhân bản chart + hộp thoại chọn symbol đa sàn, đa loại, yêu thích, icon màu"),
            ("flow:indicators_drawings_replay", "user_flow", "Thư viện chỉ báo kỹ thuật, công cụ vẽ trên canvas, Pine Script Editor / Strategy Tester và Bar Replay"),
            ("flow:watchlist_alerts_community", "user_flow", "Thanh bên phải: Watchlist, Cảnh báo giá, Object Tree/Data Window, Lịch kinh tế, Hotlists, Ideas & Chat"),
            ("api:third_party_market_feeds", "api_contract", "Proxy + SQLite cache + fallback cho API thị trường công khai bên thứ 3 (0 gọi domain web gốc)"),
        ],
        "social_video_feed": [
            ("route:/foryou", "route", "Màn hình Feed chính (cuộn mượt, autoplay, mute/unmute, thanh tiến độ)"),
            ("route:/explore", "route", "Màn hình Khám phá theo chủ đề, hashtag và tìm kiếm tức thì"),
            ("route:/profile/[username]", "route", "Trang hồ sơ người dùng, danh sách video, liked, follow/unfollow"),
            ("route:/upload", "route", "Creator Studio: tải/chọn video local, mô tả, hashtag, xuất bản"),
            ("flow:engagement_realtime", "user_flow", "Luồng Like, Bình luận phân cấp, Lưu, Chia sẻ đồng bộ giữa nhiều tài khoản"),
            ("flow:direct_messages", "user_flow", "Nhắn tin riêng giữa các user & thông báo hoạt động"),
            ("api:feed_ranking_and_cursor", "api_contract", "API phân trang cursor feed, tìm kiếm, gợi ý nội dung self-hosted"),
        ],
        "learning_platform": [
            ("route:/", "route", "Trang chủ cộng đồng, tiến độ học và khởi tạo nhanh"),
            ("route:/practice", "route", "Luồng luyện tập theo kỹ năng, chấm điểm và giải thích chi tiết"),
            ("route:/battle", "route", "Đấu trường tính giờ, ghép cặp multi-user, ELO và phần thưởng"),
            ("route:/vocabulary", "route", "Kho từ vựng cá nhân, chống trùng, ôn tập lặp lại ngắt quãng"),
            ("route:/leaderboard", "route", "Bảng xếp hạng đa người dùng theo quốc gia/toàn cầu & lịch sử giao dịch"),
            ("route:/profile", "route", "Hồ sơ cá nhân, cửa hàng vật phẩm, lịch sử luyện thi bền vững"),
            ("api:scoring_and_rewards", "api_contract", "API tính điểm/ELO/gem chống trả thưởng trùng lặp & transaction DB"),
        ],
        "ecommerce_marketplace": [
            ("route:/", "route", "Trang chủ gian hàng, danh mục, banner và tìm kiếm lọc nâng cao"),
            ("route:/product/[slug]", "route", "Chi tiết sản phẩm, biến thể, đánh giá từ nhiều user"),
            ("route:/cart_checkout", "route", "Giỏ hàng bền vững, quy trình đặt hàng, mã giảm giá và đơn hàng"),
            ("route:/seller_admin", "route", "Cổng quản trị người bán / kho hàng / quản lý đơn"),
            ("api:orders_inventory", "api_contract", "API tồn kho, đơn hàng transactional và lịch sử thanh toán giả lập"),
        ],
        "saas_dashboard": [
            ("route:/", "route", "Landing + Workspace Dashboard chính với biểu đồ/bảng tương tác"),
            ("route:/workspace", "route", "Màn hình nghiệp vụ lõi CRUD đầy đủ, lọc, sắp xếp, xuất dữ liệu"),
            ("route:/team_settings", "route", "Quản lý tổ chức, mời thành viên, phân quyền RBAC & audit log"),
            ("api:crud_and_events", "api_contract", "API REST/Realtime đầy đủ cho multi-tenant workspace"),
        ],
        "content_web_app": [
            ("route:/", "route", "Trang chủ & điều hướng chính khớp layout + tương tác gốc"),
            ("flow:core_navigation_and_search", "user_flow", "Toàn bộ luồng điều hướng, bộ lọc, tìm kiếm và biểu mẫu hoạt động thật"),
            ("flow:user_account_and_crud", "user_flow", "Tạo/sửa/xóa nội dung và lưu trạng thái bền vững theo từng user"),
            ("api:self_hosted_domain_api", "api_contract", "Toàn bộ API nghiệp vụ tự xây dựng & lưu DB nội bộ"),
        ],
    }

    for okey, cat, title in archetype_packs.get(archetype, archetype_packs["content_web_app"]):
        obligations.append({
            "obligation_key": okey,
            "category": cat,
            "title": title,
            "source_evidence": f"archetype:{archetype}",
            "status": "discovered",
        })

    for route in (discovered_routes or [])[:120]:
        clean = "/" + str(route).strip().lstrip("/").partition("?")[0].partition("#")[0][:511]
        okey = f"route:{clean}"
        if not any(o["obligation_key"] == okey for o in obligations):
            obligations.append({
                "obligation_key": okey,
                "category": "route",
                "title": f"Màn hình & luồng tại route `{clean}` (khám phá từ REA/capture)",
                "source_evidence": "rea:route_discovery",
                "status": "discovered",
            })

    return obligations


CODEX_DEFAULT_MODEL = (
    os.environ.get("SF_CODEX_DEFAULT_MODEL", "gpt-6.3-astra").strip() or "gpt-6.3-astra"
)


def choose_diverse_model_for_role(
    adapter_id: str,
    role_key: str,
    department: str = "",
    available_models: list[str] | None = None,
) -> str:
    """Spread distinct roles across independent model families to prevent echo-chamber grading and balance quota."""
    rk = (role_key or "").strip().lower()
    dept = (department or "").strip().lower()
    avail = [str(m).strip() for m in (available_models or []) if str(m).strip()]

    # Role bucket (telemetry-optimized v3.3):
    #   0 = executive/backend (neon: fast full-stack coder, 7-10m)
    #   1 = lead/critic/qa/rea (carbon: deep analytical reviewer, 6-10m)
    #   2 = frontend/ui/specialists (hydrogen: fast decisive UI builder, 4-7m)
    if rk in ("ceo", "backend_architect", "fullstack_platform_architect", "data_pipeline_engineer"):
        bucket = 0
    elif rk in (
        "team_lead",
        "ux_parity_critic",
        "qa_e2e_engineer",
        "cleanroom_security_auditor",
        "rea_analyst",
        "parity_qa_verifier",
        "parity_security_qa",
    ):
        bucket = 1
    elif rk in (
        "frontend_builder",
        "pixel_ux_engineer",
        "terminal_ux_specialist",
        "market_chart_specialist",
        "data_media_synthesizer",
    ):
        bucket = 2
    elif dept == "verification":
        bucket = 1
    elif dept in ("leadership", "reverse_engineering"):
        bucket = 1
    else:
        bucket = sum(ord(ch) for ch in rk) % 3 if rk else 0

    if adapter_id == "agy_local":
        fam_targets = ["neon", "carbon", "hydrogen"]
        want_fam = fam_targets[bucket % len(fam_targets)]
        pool = [m for m in avail if "orchestrator" not in m.lower()] if avail else [
            "gemini-4-neon-high",
            "gemini-4-carbon-high",
            "gemini-4-hydrogen-high",
        ]
        for tier in ("-high", "-medium", "-xhigh", "-low", ""):
            for m in pool:
                low = m.lower()
                if want_fam in low and (not tier or low.endswith(tier)):
                    return m
        return pool[bucket % len(pool)] if pool else f"gemini-4-{want_fam}-high"

    if adapter_id == "codex_local":
        defaults = [CODEX_DEFAULT_MODEL]
        pool = avail or defaults
        native_pool = [m for m in pool if not m.lower().startswith("cx/")]
        search_pool = native_pool or pool
        is_critic_or_analyst = (
            dept in ("verification", "advisory", "leadership", "executive")
            or any(tok in rk for tok in ("critic", "auditor", "reviewer", "analyst", "architect"))
        )
        preferred = MAJOR_CRITIC_DEFAULT_MODEL if is_critic_or_analyst else CODEX_DEFAULT_MODEL
        for target in (preferred, CODEX_DEFAULT_MODEL, "gpt-6.3-astra"):
            if target and target in search_pool:
                return target
        astra63 = next((m for m in search_pool if "6.3-astra" in m.lower()), "")
        if astra63:
            return astra63
        astra_match = next((m for m in search_pool if "astra" in m.lower()), "")
        if astra_match:
            return astra_match
        return search_pool[0]

    if adapter_id.startswith("custom_api_") or "9router" in adapter_id.lower() or adapter_id == "openai_api":
        is_9router = adapter_id == "custom_api_9router" or "9router" in adapter_id.lower()
        if not avail:
            try:
                import cli_adapters  # noqa: E402

                cfg = cli_adapters._load_config()
                acfg = (cfg.get("adapters") or {}).get(adapter_id) or {}
                loaded_pool: list[str] = []
                for cand in (
                    str(acfg.get("default_model") or "").strip(),
                    str((acfg.get("models_cache") or {}).get("cli_default_model") or "").strip(),
                ):
                    if cand and cand not in loaded_pool:
                        loaded_pool.append(cand)
                items = (acfg.get("models_cache") or {}).get("items") or []
                for it in items:
                    if isinstance(it, dict) and it.get("id"):
                        mid = str(it.get("id") or "").strip()
                        if mid and mid not in loaded_pool:
                            loaded_pool.append(mid)
                avail = loaded_pool
            except Exception:
                pass
        if avail:
            non_review = [m for m in avail if "auto-review" not in m.lower() and not m.lower().endswith("-review")]
            search_pool = non_review or avail
            api_astra = CODEX_DEFAULT_MODEL if CODEX_DEFAULT_MODEL.startswith("cx/") else f"cx/{CODEX_DEFAULT_MODEL}"
            for target in (api_astra, "cx/gpt-6.3-astra", CODEX_DEFAULT_MODEL, "gpt-6.3-astra"):
                if target and target in search_pool:
                    return target
            a63_base = next((m for m in search_pool if "6.3-astra" in m.lower() and "[1m]" not in m.lower()), "")
            if a63_base:
                return a63_base
            a63_any = next((m for m in search_pool if "6.3-astra" in m.lower()), "")
            if a63_any:
                return a63_any
            for target in ("cx/gpt-6.2-astra", "gpt-6.2-astra"):
                if target in search_pool:
                    return target
            return search_pool[0]
        if is_9router:
            return CODEX_DEFAULT_MODEL if CODEX_DEFAULT_MODEL.startswith("cx/") else f"cx/{CODEX_DEFAULT_MODEL}"
        return ""

    if avail:
        return avail[bucket % len(avail)]
    return ""


MAJOR_CRITIC_DEFAULT_GATEWAY = (
    os.environ.get("SF_KAIZEN_MAJOR_CRITIC_GATEWAY", "codex_local").strip() or "codex_local"
)
MAJOR_CRITIC_DEFAULT_MODEL = (
    os.environ.get("SF_KAIZEN_MAJOR_CRITIC_MODEL", CODEX_DEFAULT_MODEL).strip() or CODEX_DEFAULT_MODEL
)

MAJOR_OPTIMIZATION_CATEGORIES: frozenset[str] = frozenset({
    "modularize_oversized_files",
    "duplicate_code_consolidation",
    "eliminate_blocking_io_waterfalls",
    "lazy_split_heavy_imports",
    "api_get_caching_and_projection",
    "sql_projection_and_indexing",
    "unused_dependencies",
    "architecture_refactor",
    "factory_website_flow_hardening",
    "factory_error_and_qa_hardening",
    "factory_session_feedback_upgrade",
    "factory_reliability_fix",
    "factory_director_self_audit",
    "factory_kaizen_meta_upgrade",
})

# Calibrated token threshold for classifying an opportunity as a MAJOR scope task.
# Historically 15,000 when estimates were uncalibrated; with real history-calibrated estimates
# (typically 40K-300K+), keep this threshold decoupled so small tasks aren't forced into major tier.
MAJOR_TOKEN_SCOPE_THRESHOLD = max(
    50_000,
    int(os.environ.get("SF_KAIZEN_MAJOR_TOKEN_THRESHOLD", "250000") or 250_000),
)


def classify_kaizen_decision_impact(
    opportunity: dict[str, Any] | None,
    *,
    diff_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Classify whether an optimization opportunity/diff is a MAJOR decision requiring GPT-6.3-Astra critique."""
    opp = opportunity or {}
    cat = str(opp.get("category") or "").strip().lower()
    tpaths = opp.get("target_paths") if isinstance(opp.get("target_paths"), list) else []
    est_tokens = int(opp.get("estimated_tokens") or 0)
    expected_gain = float(opp.get("expected_gain_pct") or 0.0)
    reasons: list[str] = []

    if cat == "critic_suggestion" and opp.get("project_slug") == "factory":
        reasons.append("factory_critic_suggestion")
    if cat in MAJOR_OPTIMIZATION_CATEGORIES:
        reasons.append(f"major_category:{cat}")
    if est_tokens >= MAJOR_TOKEN_SCOPE_THRESHOLD:
        reasons.append(f"high_token_scope:{est_tokens}")
    if len(tpaths) >= 4:
        reasons.append(f"multi_file_targets:{len(tpaths)}")
    if expected_gain >= 20.0 and len(tpaths) >= 2:
        reasons.append(f"high_expected_gain:{expected_gain:.1f}%")

    if isinstance(diff_manifest, dict):
        files_cnt = int(diff_manifest.get("files_changed_count") or 0)
        lines_cnt = int(diff_manifest.get("lines_changed_count") or 0)
        if files_cnt >= 4:
            reasons.append(f"large_diff_files:{files_cnt}")
        if lines_cnt >= 120:
            reasons.append(f"large_diff_lines:{lines_cnt}")

    is_major = len(reasons) > 0
    return {
        "is_major": is_major,
        "tier": "major" if is_major else "standard",
        "reasons": reasons,
        "required_critic_gateway": MAJOR_CRITIC_DEFAULT_GATEWAY if is_major else "",
        "required_critic_model": MAJOR_CRITIC_DEFAULT_MODEL if is_major else "",
    }


def build_astra_major_critic_agent(
    *,
    project_slug: str,
    axis: str = "all",
    gateway_id: str = MAJOR_CRITIC_DEFAULT_GATEWAY,
    model_name: str = MAJOR_CRITIC_DEFAULT_MODEL,
) -> dict[str, Any]:
    """Build the dedicated GPT-6.3-Astra analytical & adversarial critic agent for major optimization decisions."""
    clean_model = (model_name or MAJOR_CRITIC_DEFAULT_MODEL).strip() or MAJOR_CRITIC_DEFAULT_MODEL
    clean_gw = (gateway_id or MAJOR_CRITIC_DEFAULT_GATEWAY).strip() or MAJOR_CRITIC_DEFAULT_GATEWAY
    return {
        "role_key": "astra_adversarial_analyst",
        "display_name": f"{clean_model.upper()} Adversarial Analyst & Critic",
        "department": "advisory",
        "model_gateway": clean_gw,
        "model_name": clean_model,
        "voting_weight": 2.0,
        "can_vote": True,
        "pre_execution_critic": True,
        "mandatory_for_major": True,
        "system_charter": (
            f"Phân tích kiến trúc chuyên sâu & phản biện độc lập (READ-ONLY) bằng {clean_model} cho các quyết định "
            f"tối ưu lớn trên `{project_slug}` (trục {axis}): phát hiện rủi ro regression/over-engineering, "
            "khoanh vùng lát cắt an toàn trước khi sửa code, kiểm chứng trade-off Space/Time/Energy và phủ quyết "
            "nếu thay đổi không an toàn hoặc lợi ích ảo."
        ),
    }


_CRITIC_PRIORITY_PREFIXES = (
    "claude",
    "anthropic",
    "deepseek",
    "codex",
    "custom_api_9router",
    "9router",
    "openai",
    "gemini",
    "openrouter",
    "groq",
    "ollama",
)


def _critic_sort_key(adapter_id: str) -> tuple[int, str]:
    low = (adapter_id or "").strip().lower()
    for idx, pref in enumerate(_CRITIC_PRIORITY_PREFIXES):
        if low.startswith(pref) or pref in low:
            return (idx, low)
    return (len(_CRITIC_PRIORITY_PREFIXES), low)


def resolve_asymmetric_gateway_roles(
    available_gateways: list[dict[str, Any]],
    *,
    preferred_execution_gateway: str = "agy_local",
) -> dict[str, Any]:
    """Asymmetric Multi-CLI Routing Policy (Token-Optimal Execution + Multi-CLI Adversarial Critique).

    Policy:
      - Primary Execution Gateway: ALWAYS prefers `agy_local` (or any `agy*` adapter) when verified,
        to maximize coding throughput per token.
      - Independent Review / Critique / Council Gateways: Dynamically routes to ALL OTHER verified
        CLIs/providers plugged into SoftwareFactory (`claude_local`, `deepseek_api`, `codex_local`,
        `anthropic_api`, `openrouter_api`, etc.) so external models challenge and optimize `agy`'s work.
      - Zero manual reconfiguration needed: plugging in any new verified CLI automatically adds it
        to the critic pool.
    """
    seen: list[str] = []
    for g in available_gateways or []:
        if not isinstance(g, dict):
            continue
        if "production_enabled" in g and not int(g.get("production_enabled") or 0):
            continue
        aid = str(g.get("adapter_id") or "").strip()
        if aid and aid not in seen:
            seen.append(aid)

    if not seen:
        return {
            "policy": "agy_primary_execution_external_cli_critique",
            "execution_gateway": "",
            "execution_fallbacks": [],
            "critic_gateways": [],
            "has_external_critics": False,
            "all_verified_gateways": [],
            "major_critic_gateway": "",
            "major_critic_model": "",
            "has_astra_major_critic": False,
        }

    pref = (preferred_execution_gateway or "agy_local").strip()
    exec_gw = ""
    if pref in seen:
        exec_gw = pref
    else:
        agy_match = next((a for a in seen if a.lower().startswith("agy")), "")
        exec_gw = agy_match or seen[0]

    external_critics = sorted([a for a in seen if a != exec_gw], key=_critic_sort_key)
    has_primary_astra = MAJOR_CRITIC_DEFAULT_GATEWAY in seen
    codex_proxy_api = next(
        (
            a for a in external_critics
            if a == "custom_api_9router" or "9router" in a.lower()
        ),
        "",
    )
    if not codex_proxy_api:
        try:
            import cli_adapters  # noqa: E402

            codex_proxy_api = next(
                (a for a in external_critics if cli_adapters.is_codex_proxy_api_adapter(a)),
                "",
            )
        except Exception:
            codex_proxy_api = ""
    if has_primary_astra:
        has_astra = True
        major_gw = MAJOR_CRITIC_DEFAULT_GATEWAY
        major_model = MAJOR_CRITIC_DEFAULT_MODEL
    elif codex_proxy_api:
        has_astra = True
        major_gw = codex_proxy_api
        major_model = choose_diverse_model_for_role(codex_proxy_api, "ux_parity_critic", "verification") or (
            CODEX_DEFAULT_MODEL if CODEX_DEFAULT_MODEL.startswith("cx/") else f"cx/{CODEX_DEFAULT_MODEL}"
        )
    else:
        has_astra = False
        major_gw = external_critics[0] if external_critics else ""
        major_model = ""
    return {
        "policy": "agy_primary_execution_external_cli_critique",
        "execution_gateway": exec_gw,
        "execution_fallbacks": external_critics,
        "critic_gateways": external_critics if external_critics else [exec_gw],
        "has_external_critics": len(external_critics) > 0,
        "all_verified_gateways": seen,
        "major_critic_gateway": major_gw,
        "major_critic_model": major_model,
        "has_astra_major_critic": has_astra,
    }


def design_dynamic_org_chart(
    *,
    archetype: str,
    target_url: str,
    available_gateways: list[dict[str, Any]],
    ceo_custom_roles: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Dynamically synthesize the AI company Org Chart over available Model Gateways.

    Honors Asymmetric Multi-CLI Routing:
      - Builders / Execution roles prefer `agy_local` for token-optimal implementation.
      - Independent Verifiers / Critics (`qa_e2e_engineer`, `ux_parity_critic`,
        `cleanroom_security_auditor`) are dynamically assigned to plugged-in external CLIs
        (`claude_local`, `deepseek_api`, `codex_local`, etc.) to eliminate self-grading bias.
    """
    verified = [
        g for g in available_gateways
        if int(g.get("production_enabled") or 0) == 1
    ]
    if not verified:
        verified = [{"adapter_id": "agy_local", "production_enabled": 1}]

    routing = resolve_asymmetric_gateway_roles(verified)
    primary_gw = routing["execution_gateway"] or "agy_local"
    critic_pool = routing["critic_gateways"] or [primary_gw]
    critic_gw = critic_pool[0]
    third_gw = critic_pool[1] if len(critic_pool) >= 2 else critic_gw

    host = _extract_host(target_url) or "target-site"

    roles: list[dict[str, Any]] = [
        {
            "role_key": "ceo",
            "display_name": "CEO · Mission Director",
            "department": "executive",
            "reports_to_role": None,
            "model_gateway": primary_gw,
            "voting_weight": 1.5,
            "can_vote": 1,
            "system_charter": (
                f"Chỉ huy toàn cục dự án reverse-engineer {host} đến 99% độ giống chức năng & UX. "
                "Tự cơ cấu nhân sự, chia sprint vòng lặp dài hạn, cân bằng ưu tiên theo REA Obligation Ledger "
                "và triệu tập hội đồng đồng thuận >80%."
            ),
        },
        {
            "role_key": "team_lead",
            "display_name": "Engineering Team Lead",
            "department": "leadership",
            "reports_to_role": "ceo",
            "model_gateway": primary_gw,
            "voting_weight": 1.25,
            "can_vote": 1,
            "system_charter": (
                "Điều phối kỹ thuật giữa Backend, Frontend và các Specialist; bảo vệ kiến trúc sạch, "
                "khả năng thương mại đa người dùng, phân rã task không xung đột file và kiểm soát chất lượng commit."
            ),
        },
        {
            "role_key": "rea_analyst",
            "display_name": "REA Reverse-Engineering Lead",
            "department": "reverse_engineering",
            "reports_to_role": "ceo",
            "model_gateway": critic_gw,
            "voting_weight": 1.25,
            "can_vote": 1,
            "system_charter": (
                "Chỉ dùng công cụ được phép trong danh sách lệnh của Mission. "
                "Lập bản đồ màn hình, API contract và các trường hợp biên."
            ),
        },
        {
            "role_key": "backend_architect",
            "display_name": "Full-Stack Backend & DB Architect",
            "department": "engineering",
            "reports_to_role": "team_lead",
            "model_gateway": primary_gw,
            "voting_weight": 1.0,
            "can_vote": 0,
            "system_charter": (
                "Thiết kế và lập trình 100% backend độc lập: Auth đa người dùng, RBAC, DB schema + migration, "
                "REST/WebSocket APIs self-hosted, tuyệt đối KHÔNG gọi API trang gốc."
            ),
        },
        {
            "role_key": "frontend_builder",
            "display_name": "Frontend & UX Parity Engineer",
            "department": "engineering",
            "reports_to_role": "team_lead",
            "model_gateway": primary_gw,
            "voting_weight": 1.0,
            "can_vote": 0,
            "system_charter": (
                "Xây dựng giao diện pixel-accurate và luồng tương tác mượt trên cả Desktop 1440px & Mobile 390px, "
                "khớp trạng thái loading/error/empty/animation so với web đích."
            ),
        },
        {
            "role_key": "data_media_synthesizer",
            "display_name": "Synthetic Data & Media Engineer",
            "department": "data_synth",
            "reports_to_role": "team_lead",
            "model_gateway": primary_gw,
            "voting_weight": 0.75,
            "can_vote": 0,
            "system_charter": (
                "Tự sinh dữ liệu seed đa người dùng phong phú (tài khoản, nội dung, tương tác, đồ thị xã hội) "
                "và tận dụng kho media nội bộ WD_BLACK để app sống động như sản phẩm đang vận hành thật."
            ),
        },
        {
            "role_key": "qa_e2e_engineer",
            "display_name": "Independent QA & E2E Verifier",
            "department": "verification",
            "reports_to_role": "ceo",
            "model_gateway": critic_gw,
            "voting_weight": 1.5,
            "can_vote": 1,
            "system_charter": (
                "Kiểm thử độc lập bằng TypeScript check, model tests, production build và Playwright E2E "
                "cho đa người dùng trên Desktop 1440px & Mobile 390px (gồm reload persistence)."
            ),
        },
        {
            "role_key": "ux_parity_critic",
            "display_name": "Visual & 99% UX Parity Critic",
            "department": "verification",
            "reports_to_role": "ceo",
            "model_gateway": critic_gw,
            "voting_weight": 1.5,
            "can_vote": 1,
            "system_charter": (
                "Đóng vai người dùng khó tính đối chiếu trực tiếp bản dựng với bản chụp web thật "
                "(dittu/REA screenshot diff + cảm nhận UX, spacing, font, flow) và chỉ chấm đạt khi tiến sát 99%."
            ),
        },
        {
            "role_key": "cleanroom_security_auditor",
            "display_name": "Clean-Room & Commercial Auditor",
            "department": "verification",
            "reports_to_role": "ceo",
            "model_gateway": third_gw,
            "voting_weight": 1.5,
            "can_vote": 1,
            "system_charter": (
                "Kiểm toán bắt buộc: xác minh ZERO request/hotlink tới web gốc, kiểm tra an toàn auth/multi-user "
                "và tiêu chuẩn thương mại hóa (hiệu năng, bảo mật, triển khai độc lập)."
            ),
        },
    ]

    # Dynamic domain specialist auto-spawned according to target website archetype
    specialist_by_archetype: dict[str, dict[str, Any]] = {
        "trading_terminal": {
            "role_key": "market_chart_specialist",
            "display_name": "Market Feed & Interactive Chart Specialist",
            "department": "engineering",
            "reports_to_role": "team_lead",
            "model_gateway": third_gw,
            "voting_weight": 1.0,
            "can_vote": 0,
            "system_charter": (
                "Chuyên trách biểu đồ tài chính realtime, danh mục đa sàn đầy đủ, popover/modal chọn mã, "
                "công cụ vẽ canvas, chỉ báo kỹ thuật và đồng bộ dữ liệu API công khai bên thứ 3."
            ),
        },
        "social_video_feed": {
            "role_key": "video_feed_specialist",
            "display_name": "Video Player & Feed Ranking Specialist",
            "department": "engineering",
            "reports_to_role": "team_lead",
            "model_gateway": third_gw,
            "voting_weight": 1.0,
            "can_vote": 0,
            "system_charter": (
                "Chuyên trách tối ưu trình phát video dọc/ngang, preloading, cử chỉ cuộn mượt, "
                "pipeline upload local và thuật toán xếp hạng feed/gợi ý tự xây."
            ),
        },
        "learning_platform": {
            "role_key": "gamification_specialist",
            "display_name": "Learning & Realtime Battle Specialist",
            "department": "engineering",
            "reports_to_role": "team_lead",
            "model_gateway": third_gw,
            "voting_weight": 1.0,
            "can_vote": 0,
            "system_charter": (
                "Chuyên trách logic phòng đấu tính giờ, tính ELO/thưởng chống gian lận, "
                "lưu từ vựng SRS và đồng bộ trạng thái nhiều người chơi."
            ),
        },
        "ecommerce_marketplace": {
            "role_key": "commerce_flow_specialist",
            "display_name": "Checkout & Inventory Specialist",
            "department": "engineering",
            "reports_to_role": "team_lead",
            "model_gateway": third_gw,
            "voting_weight": 1.0,
            "can_vote": 0,
            "system_charter": (
                "Chuyên trách tìm kiếm facet, giỏ hàng bền vững, quy trình checkout giao dịch an toàn "
                "và portal quản lý người bán."
            ),
        },
        "saas_dashboard": {
            "role_key": "workflow_realtime_specialist",
            "display_name": "Workspace & Realtime Sync Specialist",
            "department": "engineering",
            "reports_to_role": "team_lead",
            "model_gateway": third_gw,
            "voting_weight": 1.0,
            "can_vote": 0,
            "system_charter": (
                "Chuyên trách tương tác bảng dữ liệu lớn, phím tắt, bộ lọc phức tạp và đồng bộ multi-user realtime."
            ),
        },
    }
    if archetype in specialist_by_archetype:
        roles.append(specialist_by_archetype[archetype])

    # Merge any extra specialist roles dynamically requested by CEO
    existing_keys = {r["role_key"] for r in roles}
    for extra in ceo_custom_roles or []:
        rk = re.sub(r"[^a-z0-9_]+", "_", str(extra.get("role_key") or "").lower()).strip("_")
        if not rk or rk in existing_keys:
            continue
        dept = str(extra.get("department") or "engineering")
        if dept not in ("executive", "leadership", "reverse_engineering", "engineering", "verification", "data_synth"):
            dept = "engineering"
        roles.append({
            "role_key": rk[:40],
            "display_name": str(extra.get("display_name") or rk.replace("_", " ").title())[:80],
            "department": dept,
            "reports_to_role": str(extra.get("reports_to_role") or "team_lead"),
            "model_gateway": critic_gw if dept == "verification" else primary_gw,
            "voting_weight": float(extra.get("voting_weight") or (1.25 if dept == "verification" else 1.0)),
            "can_vote": 1 if extra.get("can_vote") or dept == "verification" else 0,
            "system_charter": str(extra.get("system_charter") or "Dynamic specialist spawned by Mission CEO.")[:600],
        })
        existing_keys.add(rk)

    # Assign explicit diverse default models per role so builders, critics, and voters never pile onto one model
    for r in roles:
        if not r.get("model_name"):
            r["model_name"] = choose_diverse_model_for_role(
                str(r.get("model_gateway") or ""),
                str(r.get("role_key") or ""),
                str(r.get("department") or ""),
            )

    return roles


_CAPABILITY_PROBES: list[dict[str, Any]] = [
    {
        "key": "telegram_integration",
        "title": "Kết nối & gửi thông báo Telegram thật (API link bot + backend dispatch qua Telegram Bot API)",
        "target_patterns": [r"/api/telegram", r"Kết nối Telegram", r"tgConnect", r"t\.me/"],
        "impl_patterns": [r"api\.telegram\.org", r"TELEGRAM_BOT_TOKEN", r"/api/telegram"],
        "require_all_impl": False,
        "must_include": [r"api\.telegram\.org"],
        "stub_hint": "UI có lưu Telegram Chat ID nhưng backend chưa gọi thật Telegram Bot API (`api.telegram.org/bot.../sendMessage`) hoặc thiếu luồng `/api/telegram/link` kết nối bot.",
    },
    {
        "key": "email_notifications",
        "title": "Gửi cảnh báo qua Email kể cả khi đóng web (checkbox email + backend SMTP/Resend + server worker)",
        "target_patterns": [r"Gửi email", r"Send email", r"alMail", r"sendEmail"],
        "impl_patterns": [r"nodemailer", r"SMTP_HOST", r"RESEND_API_KEY", r"api\.resend\.com", r"sendAlertEmail", r"sendEmailNotification"],
        "must_include": [r"(?:SMTP_HOST|RESEND_API_KEY|api\.resend\.com|nodemailer|sendAlertEmail)"],
        "stub_hint": "Web đích có tuỳ chọn 'Send email (even when the website is closed)' nhưng backend chưa có kênh gửi email (SMTP/Resend) & background alert worker.",
    },
    {
        "key": "browser_notifications",
        "title": "Thông báo trình duyệt thật (Web Notification API: requestPermission + new Notification)",
        "target_patterns": [r"Notification\.requestPermission", r"\"Notification\"\s+in\s+window", r"Browser notifications", r"Thông báo của trình duyệt"],
        "impl_patterns": [r"Notification\.requestPermission", r"new\s+Notification\s*\("],
        "must_include": [r"new\s+Notification\s*\("],
        "stub_hint": "Web đích hỗ trợ Browser Notifications nhưng frontend chưa gọi `Notification.requestPermission()` và `new Notification(...)`.",
    },
    {
        "key": "web_audio_sound",
        "title": "Âm thanh cảnh báo trên web (Web Audio API beep/chime khi alert kích hoạt)",
        "target_patterns": [r"AudioContext", r"webkitAudioContext", r"createOscillator", r"Popup \+ sound"],
        "impl_patterns": [r"AudioContext", r"webkitAudioContext", r"new\s+Audio\s*\("],
        "must_include": [r"(?:AudioContext|webkitAudioContext|new\s+Audio\s*\()"],
        "stub_hint": "Web đích phát âm thanh cảnh báo (`AudioContext` beep) khi alert nổ, nhưng frontend hiện mới có toast chữ chưa có âm thanh.",
    },
    {
        "key": "alert_modal_and_expiry",
        "title": "Hộp thoại Create Alert đầy đủ (Modal riêng Alt+A, chọn Price/Indicator, Expires datetime, 4 kênh thông báo)",
        "target_patterns": [r"openAlertDialog", r"Tạo cảnh báo", r"alExp", r"expires"],
        "impl_patterns": [r"expiresAt", r"expires_at", r"AlertModal", r"alertModalOpen"],
        "must_include": [r"(?:expiresAt|expires_at)", r"(?:AlertModal|alertModalOpen|createAlertModal)"],
        "stub_hint": "Web đích có hộp thoại Modal `Create alert` đầy đủ (trường `Expires`, chọn nguồn Price/Indicator, 4 kênh thông báo), hiện bản dựng mới chỉ là form rút gọn trong sidebar.",
    },
    {
        "key": "chart_or_workspace_settings",
        "title": "Hộp thoại Cài đặt biểu đồ / không gian làm việc (màu nến, lưới, watermark, phiên, múi giờ)",
        "target_patterns": [r"openChartSettings", r"Cài đặt biểu đồ"],
        "impl_patterns": [r"ChartSettingsModal", r"chartSettingsOpen", r"showGrid", r"watermarkVisible"],
        "must_include": [r"(?:ChartSettingsModal|chartSettingsOpen|settingsModalOpen)"],
        "stub_hint": "Web đích có hộp thoại `Cài đặt biểu đồ` (tuỳ chỉnh màu nến, lưới, watermark, thang giá...) nhưng bản dựng chưa có modal cài đặt này.",
    },
    {
        "key": "go_to_date_and_quick_interval",
        "title": "Hộp thoại Đi tới ngày (Go to Date) & Đổi khung thời gian nhanh bằng bàn phím",
        "target_patterns": [r"Đi tới ngày", r"openIntervalBox"],
        "impl_patterns": [r"goToDate", r"GoToDate", r"intervalBoxOpen", r"quickInterval"],
        "must_include": [r"(?:goToDate|GoToDate|gotoDateOpen)"],
        "stub_hint": "Web đích có hộp thoại `Đi tới ngày` (`Alt+G`) & hộp đổi khung nhanh khi gõ số, nhưng bản dựng chưa triển khai.",
    },
    {
        "key": "drawing_context_menu_and_settings",
        "title": "Menu chuột phải & hộp thoại Cài đặt hình vẽ (Clone, Lock, Hide, Front/Back, Create Alert từ đường vẽ)",
        "target_patterns": [r"openDrawMenu", r"openDrawSettings"],
        "impl_patterns": [r"onContextMenu", r"drawSettings", r"bringToFront", r"sendToBack"],
        "must_include": [r"onContextMenu", r"(?:drawSettings|bringToFront|cloneDrawing)"],
        "stub_hint": "Web đích có menu chuột phải & cài đặt chi tiết cho từng hình vẽ (Nhân bản, Khoá, Ẩn, Lên trên/Xuống dưới, Tạo cảnh báo từ đường vẽ).",
    },
]


def extract_interactive_surface_from_scripts(exported_scripts_dir: Path) -> dict[str, Any]:
    """Statically mine modals, popovers/menus, keyboard shortcuts, capabilities, and 3rd-party hosts from REA scripts."""
    modals: set[str] = set()
    menus: set[str] = set()
    shortcuts: set[str] = set()
    api_paths: set[str] = set()
    external_hosts: set[str] = set()
    detected_capabilities: list[dict[str, str]] = []
    combined_chunks: list[str] = []

    budget = 24 * 1024 * 1024
    if exported_scripts_dir.is_dir() and exported_scripts_dir.resolve() == exported_scripts_dir.absolute():
        for fp in sorted(exported_scripts_dir.glob("*.js"))[:100]:
            try:
                if fp.is_symlink() or not fp.is_file() or fp.stat().st_size > min(2_000_000, budget):
                    continue
                budget -= fp.stat().st_size
                txt = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            combined_chunks.append(txt)
            for m in re.findall(r"[\"'`](/api/[a-zA-Z0-9_./:?=&${}-]+)[\"'`]", txt):
                api_paths.add(m.partition("?")[0][:512])
            for m in re.findall(r"(?:dialog|openModal|showModal|openDialog)\s*\(\s*[\"'`]([^\"'`]{2,80})[\"'`]", txt):
                modals.add(m.strip())
            for m in re.findall(r"function\s+([a-zA-Z0-9_]*(?:Menu|Modal|Dialog|Box|Settings|Manager)[a-zA-Z0-9_]*)\s*\(", txt):
                if "menu" in m.lower():
                    menus.add(m)
                else:
                    modals.add(m)
            for m in re.findall(r"(?:Ctrl|Alt|Shift|Cmd|Meta)(?:\+(?:Ctrl|Alt|Shift|Cmd|Meta))*\+[A-Za-z0-9/]", txt):
                shortcuts.add(m)
            for m in re.findall(r"https://([a-zA-Z0-9.-]+\.[a-zA-Z]{2,})(?:/|[\"'`])", txt):
                low_h = m.lower()
                if not any(skip in low_h for skip in ("w3.org", "mozilla.org", "github.com", "fonts.googleapis.com", "fonts.gstatic.com")):
                    external_hosts.add(low_h)

    combined = "\n".join(combined_chunks)
    if combined:
        for probe in _CAPABILITY_PROBES:
            if any(re.search(pat, combined, re.I) for pat in probe["target_patterns"]):
                detected_capabilities.append({
                    "key": probe["key"],
                    "title": probe["title"],
                })

    return {
        "modals_and_dialogs": sorted(modals)[:50],
        "popovers_and_menus": sorted(menus)[:50],
        "keyboard_shortcuts": sorted(shortcuts)[:50],
        "api_paths": sorted(api_paths)[:60],
        "observed_external_hosts": sorted(external_hosts)[:30],
        "detected_capabilities": detected_capabilities,
    }


def audit_parity_reality(workspace_path: Path, artifacts_dir: Path | None = None) -> dict[str, Any]:
    """Deterministic Anti-Stub & Deep Parity Reality Gate comparing target capabilities against built workspace code.

    Prevents AI Critics from inflating scores to 99% when modals, integrations (Telegram/Email/Browser Push/Sound),
    or backend delivery workers are missing or UI-only stubs.
    """
    ws = Path(workspace_path)
    art = artifacts_dir or (ws / ".mission-artifacts")
    exp_dir = art / "exported-scripts"
    surface_file = art / "interactive-surface-map.json"

    surface: dict[str, Any] = {}
    if exp_dir.is_dir() and any(exp_dir.glob("*.js")):
        surface = extract_interactive_surface_from_scripts(exp_dir)
        try:
            art.mkdir(parents=True, exist_ok=True)
            surface_file.write_text(json.dumps(surface, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
    elif surface_file.is_file():
        try:
            surface = json.loads(surface_file.read_text(encoding="utf-8"))
        except Exception:
            surface = {}

    detected_caps = surface.get("detected_capabilities") or []
    if not detected_caps:
        return {
            "passed": True,
            "score_cap_pct": 100.0,
            "findings": [],
            "verified_capabilities": [],
            "missing_capabilities": [],
            "target_dialogs_count": len(surface.get("modals_and_dialogs") or []),
            "target_menus_count": len(surface.get("popovers_and_menus") or []),
        }

    # Read built application source code (excluding .mission-artifacts / node_modules / .next)
    src_chunks: list[str] = []
    for cur_root, dirs, files in os.walk(ws):
        dirs[:] = [d for d in dirs if d not in _SCAN_SKIP_DIRS]
        for fn in files:
            p = Path(cur_root) / fn
            if p.suffix.lower() not in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".py"):
                continue
            try:
                src_chunks.append(p.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
    built_code = "\n".join(src_chunks)

    probe_by_key = {p["key"]: p for p in _CAPABILITY_PROBES}
    verified_caps: list[str] = []
    missing_caps: list[dict[str, str]] = []
    findings: list[str] = []

    for cap in detected_caps:
        ckey = str(cap.get("key") or "")
        probe = probe_by_key.get(ckey)
        if not probe:
            continue
        must_pats = probe.get("must_include") or []
        ok_must = all(bool(re.search(pat, built_code, re.I)) for pat in must_pats) if must_pats else True
        ok_any = any(bool(re.search(pat, built_code, re.I)) for pat in (probe.get("impl_patterns") or []))
        if ok_must and ok_any:
            verified_caps.append(ckey)
        else:
            missing_caps.append({"key": ckey, "title": probe["title"], "hint": probe["stub_hint"]})
            findings.append(f"[ANTI-STUB REALITY GAP · {ckey}] {probe['stub_hint']}")

    passed = len(missing_caps) == 0
    # Strict hard cap whenever real target capabilities are missing or stubbed
    score_cap = 100.0 if passed else max(76.0, round(96.0 - 2.5 * len(missing_caps), 1))
    report = {
        "passed": passed,
        "score_cap_pct": score_cap,
        "findings": findings,
        "verified_capabilities": verified_caps,
        "missing_capabilities": missing_caps,
        "target_dialogs_count": len(surface.get("modals_and_dialogs") or []),
        "target_menus_count": len(surface.get("popovers_and_menus") or []),
    }
    try:
        (art / "parity-reality-audit.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass
    return report


def _rea_origin(url):
    try:
        p = urllib.parse.urlsplit(url)
        if p.scheme in ("http", "https") and p.hostname and p.username is None:
            return p.scheme, p.hostname, p.port if p.port is not None else (443 if p.scheme == "https" else 80)
    except ValueError:
        pass
    return None


def run_rea_discovery_step(
    *,
    resolved_url: str,
    artifacts_dir: Path,
    chrome_debug_port: int = 9222,
    run_external_tools: bool = True,
    blocked: dict[str, str] | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Execute bounded REA + Perfectclone + Dittu discovery passes onto WD_BLACK artifacts dir."""
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    summary: dict[str, Any] = {
        "resolved_url": resolved_url,
        "artifacts_dir": str(artifacts_dir),
        "rea_targets": [],
        "rea_ledger_path": "",
        "perfectclone_dir": "",
        "dittu_dir": "",
        "discovered_routes": [],
        "notes": [],
    }
    if not run_external_tools or blocked is None:
        summary["notes"].append("External CLI capture skipped (dry/offline execution mode).")
        return summary

    # 1. REA: check live CDP targets on designated Chrome profile if open
    if _WRAPPER_REPOS[REA_WRAPPER] not in blocked and REA_WRAPPER.is_file():
        cdp_url = f"http://127.0.0.1:{int(chrome_debug_port)}"
        matched_target_id = ""
        target_origin = _rea_origin(resolved_url)
        summary["capture_status"] = "no_target"
        try:
            res = subprocess.run(
                [str(REA_WRAPPER), "list-browser-targets", cdp_url, "--json"],
                capture_output=True,
                text=True,
                timeout=12,
            )
            if res.returncode == 0 and res.stdout.strip():
                parsed = json.loads(res.stdout)
                summary["notes"].append(f"REA attached to Chrome CDP port {chrome_debug_port}.")
                targets = ((parsed.get("normalized_result") or {}).get("targets") or []) if isinstance(parsed, dict) else []
                resolved_path = (urllib.parse.urlparse(resolved_url).path or "/").rstrip("/")
                best_score = -1
                for t in targets:
                    t_url = str(t.get("url") or "")
                    if not target_origin or _rea_origin(t_url) != target_origin:
                        continue
                    # Keep unrelated browser tabs, URL parameters and titles out of the project.
                    summary["rea_targets"].append({"path":urllib.parse.urlsplit(t_url).path[:512]})
                    t_path = (urllib.parse.urlparse(t_url).path or "/").rstrip("/")
                    score = 1
                    if not is_auth_or_onboarding_url(t_url):
                        score += 10
                    if resolved_path and t_path == resolved_path:
                        score += 50
                    elif "/overview" in t_path or "/dashboard" in t_path:
                        score += 20
                    if score > best_score:
                        best_score = score
                        matched_target_id = str(t.get("target_id") or "")
        except Exception as exc:
            summary["notes"].append(f"REA CDP target probe deferred: {str(exc)[:120]}")

        # 1b. If a live tab for target_url is open in Chrome CDP, capture full DOM/scripts/screenshot automatically!
        if matched_target_id:
            summary["capture_status"] = "inspection_failed"
            inspect_out = artifacts_dir / "rea-full-inspect.json"
            if force_refresh or not inspect_out.exists():
                if force_refresh and inspect_out.exists():
                    try:
                        inspect_out.unlink()
                    except OSError:
                        pass
                try:
                    inspected = subprocess.run(
                        [
                            str(REA_WRAPPER),
                            "inspect-web-page",
                            cdp_url,
                            matched_target_id,
                            "--observation-ms",
                            "2500",
                            "--include-accessibility-text",
                            "--include-json-body-shapes",
                            "--include-script-sources",
                            "--detail",
                            "summary",
                            "--evidence_output",
                            str(inspect_out),
                            "--json",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=25,
                    )
                    if inspected.returncode != 0:
                        summary["notes"].append("REA inspection did not complete.")
                    elif inspect_out.is_file() and inspect_out.resolve() == inspect_out.absolute():
                        summary["notes"].append(f"REA captured full page inspection ({inspect_out.stat().st_size} bytes).")
                        # Extract scripts & API paths into exported-scripts/ and site-recon-summary.md
                        try:
                            bundle = json.loads(inspect_out.read_text(encoding="utf-8"))
                            nr = (bundle.get("records") or [{}])[0].get("normalized_result") or {}
                            exp_dir = artifacts_dir / "exported-scripts"
                            exp_dir.mkdir(parents=True, exist_ok=True)
                            contracts = mission_schema.capture(nr, resolved_url)
                            if not nr or _rea_origin((nr.get("target") or {}).get("url", "")) != target_origin:
                                raise ValueError("unexpected target")
                            summary["response_contracts"] = contracts
                            api_paths: set[str] = set(contracts)
                            for idx, s_item in enumerate((nr.get("scripts") or {}).get("items") or []):
                                s_url = str(s_item.get("url") or f"script_{idx}.js")
                                s_txt = ((s_item.get("source") or {}).get("artifact") or {}).get("text") or ""
                                if s_txt:
                                    fn = re.sub(r"[^a-zA-Z0-9._-]+", "_", s_url.split("/")[-1].split("?")[0] or f"script_{idx}.js")
                                    if exp_dir.resolve() != exp_dir.absolute() or not isinstance(s_txt, str):
                                        continue
                                    output = exp_dir / (f"{idx:04}_" + fn[:145] + ("" if fn[:145].endswith(".js") else ".js"))
                                    if output.is_symlink() or (output.exists() and output.stat().st_nlink != 1):
                                        continue
                                    output.write_text(s_txt, encoding="utf-8")
                                    for mp in re.findall(r"[\"'`](/api/[a-zA-Z0-9_./:?=&${}-]+)[\"'`]", s_txt):
                                        api_paths.add(mp.partition("?")[0][:512])
                            if api_paths:
                                summary["discovered_routes"] = sorted(api_paths)[:100]
                            surface = extract_interactive_surface_from_scripts(exp_dir)
                            summary["interactive_surface"] = surface
                            (artifacts_dir / "interactive-surface-map.json").write_text(
                                json.dumps(surface, ensure_ascii=False, indent=2),
                                encoding="utf-8",
                            )
                            recon_md = artifacts_dir / "site-recon-summary.md"
                            if force_refresh or not recon_md.exists():
                                target_meta = nr.get("target") or {}
                                recon_md.write_text(
                                    f"# Automated REA Site Recon — {target_meta.get('title') or resolved_url}\n\n"
                                    f"- Live URL: `{target_meta.get('url') or resolved_url}`\n"
                                    f"- Exported Scripts: `{len(list(exp_dir.glob('*')))}` files in `.mission-artifacts/exported-scripts/`\n"
                                    f"- Discovered API Surface ({len(api_paths)}):\n"
                                    + "\n".join(f"  - `{p}`" for p in sorted(api_paths)[:40])
                                    + f"\n\n## Interactive Surfaces (Modals, Popovers, Menus & Shortcuts)\n"
                                    f"- Modals/Dialogs ({len(surface['modals_and_dialogs'])}): {', '.join(surface['modals_and_dialogs'][:20]) or 'inspect DOM'}\n"
                                    f"- Menus/Popovers ({len(surface['popovers_and_menus'])}): {', '.join(surface['popovers_and_menus'][:20]) or 'inspect DOM'}\n"
                                    f"- Keyboard Shortcuts ({len(surface['keyboard_shortcuts'])}): {', '.join(surface['keyboard_shortcuts'][:20]) or 'none detected'}\n"
                                    f"- Observed External Hosts ({len(surface['observed_external_hosts'])}): {', '.join(surface['observed_external_hosts'][:15]) or 'none'}\n",
                                    encoding="utf-8",
                                )
                            summary["capture_status"] = "captured"
                        except Exception as exc:
                            summary["notes"].append("REA evidence could not be processed · " + type(exc).__name__)
                except Exception as exc:
                    summary["notes"].append("REA inspection failed · " + type(exc).__name__)
            elif inspect_out.is_file() and inspect_out.resolve() == inspect_out.absolute():
                try:
                    bundle = json.loads(inspect_out.read_text(encoding="utf-8"))
                    nr = bundle["records"][0]["normalized_result"]
                    if _rea_origin(nr["target"]["url"]) == target_origin:
                        contracts = mission_schema.capture(nr, resolved_url)
                        surface = extract_interactive_surface_from_scripts(artifacts_dir / "exported-scripts")
                        summary.update(response_contracts=contracts, interactive_surface=surface, capture_status="cached",
                                       discovered_routes=sorted(set(contracts) | set(surface.get("api_paths", [])))[:100])
                except (OSError, TypeError, KeyError, ValueError, IndexError, RecursionError):
                    summary["notes"].append("Invalid cached inspection.")

            shot_png = artifacts_dir / "reference-live.png"
            if force_refresh or not shot_png.exists():
                try:
                    s_res = subprocess.run(
                        [str(REA_WRAPPER), "capture-web-screenshot", cdp_url, matched_target_id, "--json"],
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    if s_res.returncode == 0 and s_res.stdout.strip():
                        import base64
                        s_obj = json.loads(s_res.stdout)
                        b64 = ((s_obj.get("normalized_result") or {}).get("artifact") or {}).get("data_base64")
                        if b64:
                            shot_png.write_bytes(base64.b64decode(b64))
                            summary["notes"].append(f"REA captured reference screenshot ({shot_png.stat().st_size} bytes).")
                except Exception:
                    pass

        # 2. REA: seed canonical Reconstruction Obligation Ledger structure
        empty_ledger_req = json.dumps({
            "evidence_bundle": {
                "evidence_format": 2,
                "artifacts": [],
                "providers": [],
                "environments": [],
                "scenarios": [],
                "captures": [],
                "unknowns": [],
                "records": [],
            },
            "reviewed_obligations": [],
            "manifest": {"bindings": [], "contradictions": []},
        })
        try:
            res = subprocess.run(
                [str(REA_WRAPPER), "build-reconstruction-obligation-ledger", empty_ledger_req, "--json"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if res.returncode == 0 and res.stdout.strip():
                ledger_p = artifacts_dir / "rea-obligation-ledger.json"
                ledger_p.write_text(res.stdout, encoding="utf-8")
                summary["rea_ledger_path"] = str(ledger_p)
                summary["notes"].append("REA Reconstruction Obligation Ledger initialized.")
        except Exception as exc:
            summary["notes"].append(f"REA ledger init note: {str(exc)[:120]}")

    # 3. Record ready commands for agent workers (heavy full-site perfectclone/dittu capture is run
    #    bounded inside the discovery worker turn to respect Mac mini M4 24GB RAM governor)
    summary["commands"] = {
        "rea_inspect_page": f"{REA_WRAPPER} inspect-web-page http://127.0.0.1:{int(chrome_debug_port)} --json",
        "rea_export_scripts": f"{REA_WRAPPER} export-web-scripts --help",
        "rea_obligation_ledger": f"{REA_WRAPPER} build-reconstruction-obligation-ledger --help",
        "rea_eval_coverage": f"{REA_WRAPPER} evaluate-reconstruction-coverage --help",
        "perfectclone_snapshot": (
            f"{PERFECTCLONE_WRAPPER} clone {resolved_url} -o {artifacts_dir / 'perfectclone'} --max-pages 3"
        ),
        "dittu_extract": (
            f"{DITTU_WRAPPER} clone {resolved_url} -o {artifacts_dir / 'dittu'} --build -y"
        ),
    }
    for path, repo in _WRAPPER_REPOS.items():
        if repo in blocked:
            summary["commands"] = {k: v for k, v in summary["commands"].items() if not v.startswith(str(path))}
            summary["notes"].append(f"Skipped {repo} (safety audit)")
    return summary


# ── Pluggable Playbook Catalog (Key #1 Active + Extensible Architecture) ──────

PLAYBOOK_CATALOG: list[dict[str, Any]] = [
    {
        "key": "website-reverse-engineer",
        "badge": "KEY #1 · ACTIVE",
        "name": "Website Reverse Engineer (99% Full-Stack Clone)",
        "description": (
            "Thả URL web đích → Preflight & Blackbox Auto-Login (Session → Auto-Signup/Gmail OTP → Google OAuth) "
            "tự động đăng nhập Chrome 100% → tự sinh tổ chức AI (CEO, Team Lead, REA Analyst, Full-Stack Builders, "
            "QA, UX Critic) chạy vòng lặp dài ngày với công cụ được phép để xây web app "
            "multi-user thương mại hóa được, 0 gọi API gốc, đạt 99% giống chức năng & UX."
        ),
        "status": "active",
        "requires_target_url": True,
        "default_horizon_hours": 168,
        "default_max_iterations": MISSION_ITERATION_BATCH,
        "default_target_parity_pct": 99.0,
        "default_consensus_threshold_pct": 80.0,
        "toolchain": ["blackbox-login", "morluto/rea", "perfectclone", "dittu", "playwright-e2e", "clean-room-scanner"],
        "phases": [
            {"key": "preflight", "label": "Preflight & Tài nguyên"},
            {"key": "discovery_rea", "label": "REA + Capture Bản đồ"},
            {"key": "org_bootstrap", "label": "Tự sinh Tổ chức AI"},
            {"key": "architecture_spec", "label": "Backend & Spec"},
            {"key": "build_loop", "label": "Vòng lặp Xây dựng"},
            {"key": "verify_compare", "label": "Đối chiếu 99% & E2E"},
            {"key": "consensus_gate", "label": "Đồng thuận >80%"},
            {"key": "release_ready", "label": "Build & Live Deploy"},
        ],
    },
    {
        "key": "subtractive-code-surgeon",
        "badge": "KEY #2 · SPACE · ACTIVE",
        "name": "Subtractive Code Surgeon (Tối ưu Dung lượng)",
        "description": (
            "Trục 1 (Space): Cắt bỏ dead code, unused exports, duplicate blocks, CSS/bundle thừa và "
            "dependency phình to trên git worktree cô lập với khóa bất biến 100% E2E + Pareto Ratchet."
        ),
        "status": "active",
        "axis": "space",
        "requires_target_url": False,
        "default_horizon_hours": 168,
        "default_max_iterations": 200,
        "default_target_parity_pct": 100.0,
        "default_consensus_threshold_pct": 80.0,
        "toolchain": ["kaizen-3d-benchmark", "immutable-harness-guard", "pareto-ratchet", "worktree-verifier"],
        "phases": [
            {"key": "observe_3d", "label": "Đo 3D (0-Token)"},
            {"key": "prioritize", "label": "Xếp hạng ROI"},
            {"key": "surgical_slice", "label": "Cắt lát cô lập"},
            {"key": "immutable_verify", "label": "Khóa bất biến & Pareto"},
            {"key": "consensus_gate", "label": "Đồng thuận >80%"},
            {"key": "auto_merge_h1", "label": "Auto-Merge + H1 Rollback"},
        ],
    },
    {
        "key": "turbo-speed-optimizer",
        "badge": "KEY #3 · TIME · ACTIVE",
        "name": "Turbo Speed Optimizer (Tối ưu Thời gian x10–x100)",
        "description": (
            "Trục 2 (Time): Profile và triệt tiêu waterfall, sync I/O, SELECT *, bundle blocking; "
            "bổ sung cache/index & symbol-index nóng để tăng tốc sản phẩm và tốc độ vòng lặp agent."
        ),
        "status": "active",
        "axis": "time",
        "requires_target_url": False,
        "default_horizon_hours": 168,
        "default_max_iterations": 200,
        "default_target_parity_pct": 100.0,
        "default_consensus_threshold_pct": 80.0,
        "toolchain": ["kaizen-3d-benchmark", "http-latency-probe", "pareto-ratchet", "worktree-verifier"],
        "phases": [
            {"key": "observe_3d", "label": "Benchmark Tốc độ"},
            {"key": "prioritize", "label": "Chọn Bottleneck"},
            {"key": "turbo_optimize", "label": "Tối ưu Worktree"},
            {"key": "immutable_verify", "label": "Đo Speedup & Pareto"},
            {"key": "consensus_gate", "label": "Đồng thuận >80%"},
            {"key": "auto_merge_h1", "label": "Auto-Merge + H1 Rollback"},
        ],
    },
    {
        "key": "energy-architecture-hardener",
        "badge": "KEY #4 · ENERGY · ACTIVE",
        "name": "Energy & Architecture Hardener (Tối ưu Năng lượng & Token)",
        "description": (
            "Trục 3 (Energy): Tách module phình to gây tốn token context, đưa lint/type về 0 lỗi, "
            "cập nhật project-os/symbol-index và chưng cất mẫu kiểm thử để giảm tối đa token mỗi lần sửa."
        ),
        "status": "active",
        "axis": "energy",
        "requires_target_url": False,
        "default_horizon_hours": 168,
        "default_max_iterations": 200,
        "default_target_parity_pct": 100.0,
        "default_consensus_threshold_pct": 80.0,
        "toolchain": ["kaizen-3d-benchmark", "context-compiler", "pareto-ratchet", "auto-distiller"],
        "phases": [
            {"key": "observe_3d", "label": "Đo Token & Lint"},
            {"key": "prioritize", "label": "Chọn Điểm Nghẽn"},
            {"key": "harden_refactor", "label": "Chuẩn hóa Kiến trúc"},
            {"key": "immutable_verify", "label": "Verify & Pareto"},
            {"key": "consensus_gate", "label": "Đồng thuận >80%"},
            {"key": "distill_janitor", "label": "Auto-Merge & Chưng cất"},
        ],
    },
    {
        "key": "custom-long-horizon-loop",
        "badge": "KEY #5 · EXTENSIBLE SLOT",
        "name": "Custom Long-Horizon Engineering Mission (Extensible)",
        "description": (
            "Khung mở rộng cho các nhiệm vụ vòng lặp dài ngày tiếp theo (Daily GitHub Scout, "
            "External Oracle, SaaS từ đầu) dùng chung Mission Engine & hội đồng >80%."
        ),
        "status": "planned",
        "requires_target_url": False,
        "default_horizon_hours": 72,
        "default_max_iterations": 60,
        "default_target_parity_pct": 95.0,
        "default_consensus_threshold_pct": 80.0,
        "toolchain": ["multi-agent-org", "consensus-council", "worktree-verifier"],
        "phases": [
            {"key": "preflight", "label": "Preflight"},
            {"key": "org_bootstrap", "label": "Org Bootstrap"},
            {"key": "build_loop", "label": "Build Loop"},
            {"key": "consensus_gate", "label": "Consensus >80%"},
        ],
    },
]


def design_kaizen_org_chart(
    *,
    axis: str,
    verified_gateways: list[dict[str, Any]],
    project_slug: str,
    preferred_execution_gateway: str = "agy_local",
    is_major: bool = False,
    major_critic_gateway: str = MAJOR_CRITIC_DEFAULT_GATEWAY,
    major_critic_model: str = MAJOR_CRITIC_DEFAULT_MODEL,
    opportunity_category: str = "",
) -> list[dict[str, Any]]:
    """Dynamically spawn an ephemeral Kaizen specialist (AGY execution) + external-CLI critic council (>80%).

    When `is_major=True` and `major_critic_gateway` (`codex_local`) is verified, spawns a dedicated
    `GPT-6.3-Astra` Adversarial Analyst & Critic agent (`pre_execution_critic=True`, `voting_weight=2.0`)
    to analyze & challenge the decision BEFORE execution and audit the diff AFTER execution.
    """
    ax = str(axis or "space").strip().lower()
    routing = resolve_asymmetric_gateway_roles(
        verified_gateways,
        preferred_execution_gateway=preferred_execution_gateway,
    )
    builder_gw = routing["execution_gateway"] or "deterministic_local"
    critic_pool = routing["critic_gateways"] or [builder_gw]

    def _pick_critic(idx: int) -> str:
        return critic_pool[idx % len(critic_pool)] if critic_pool else builder_gw

    specialist_meta = {
        "space": (
            "code_surgeon",
            "Subtractive Code Surgeon",
            "Delete dead exports, duplicate blocks, unused dependencies, and bloat while keeping 100% functional & UX parity.",
        ),
        "time": (
            "turbo_perf_engineer",
            "Turbo Performance Engineer",
            "Eliminate latency waterfalls, blocking I/O, uncached GET routes, eager heavy bundles, and slow queries.",
        ),
        "energy": (
            "architect_hardener",
            "Energy & Architecture Hardener",
            "Decompose oversized modules to minimize LLM context tokens, drive lint/type errors to zero, and preserve clean boundaries.",
        ),
    }
    sp_key, sp_name, sp_charter = specialist_meta.get(ax, specialist_meta["space"])
    cat_low = str(opportunity_category or "").strip().lower()
    if project_slug == "factory" and cat_low.startswith("factory_"):
        sp_name = f"Factory Core Self-Optimization Engineer ({sp_name})"
        sp_charter = (
            "Upgrade SoftwareFactory's own core pipelines first (web-app build & website-rebuild-by-link flow, "
            "error-checking & project-optimization accuracy, multi-session chat/planning reliability & 24GB RAM governor) "
            "with minimal blast radius and 100% test preservation."
        )

    roles: list[dict[str, Any]] = [
        {
            "role_key": "kaizen_director",
            "display_name": "Factory Meta-Director",
            "department": "executive",
            "model_gateway": builder_gw,
            "model_name": choose_diverse_model_for_role(builder_gw, "ceo", "executive"),
            "voting_weight": 1.0,
            "can_vote": False,
            "system_charter": f"Select highest-ROI {ax} optimization slice for {project_slug} within daily energy budget.",
        },
        {
            "role_key": sp_key,
            "display_name": sp_name,
            "department": "engineering",
            "model_gateway": builder_gw,
            "model_name": choose_diverse_model_for_role(builder_gw, "backend_architect", "engineering"),
            "voting_weight": 0.0,
            "can_vote": False,
            "system_charter": sp_charter,
        },
    ]

    all_verified_gws = routing.get("all_verified_gateways") or []
    eff_major_gw = ""
    eff_major_model = major_critic_model
    if is_major:
        if major_critic_gateway in all_verified_gws:
            eff_major_gw = major_critic_gateway
            eff_major_model = major_critic_model
        elif (
            major_critic_gateway == MAJOR_CRITIC_DEFAULT_GATEWAY
            and routing.get("has_astra_major_critic")
            and routing.get("major_critic_gateway") in all_verified_gws
        ):
            eff_major_gw = str(routing["major_critic_gateway"])
            eff_major_model = str(routing.get("major_critic_model") or "") or choose_diverse_model_for_role(
                eff_major_gw, "ux_parity_critic", "verification"
            )
    if is_major and eff_major_gw:
        roles.append(
            build_astra_major_critic_agent(
                project_slug=project_slug,
                axis=ax,
                gateway_id=eff_major_gw,
                model_name=eff_major_model,
            )
        )

    roles.extend([
        {
            "role_key": "invariant_qa_auditor",
            "display_name": "Independent Invariant QA Auditor",
            "department": "verification",
            "model_gateway": _pick_critic(0),
            "model_name": choose_diverse_model_for_role(_pick_critic(0), "qa_e2e_engineer", "verification"),
            "voting_weight": 1.5,
            "can_vote": True,
            "system_charter": "Verify immutable test harness integrity, zero test regressions, and zero behavior loss.",
        },
        {
            "role_key": "pareto_critic",
            "display_name": "3D Pareto Frontier Critic",
            "department": "verification",
            "model_gateway": _pick_critic(1),
            "model_name": choose_diverse_model_for_role(_pick_critic(1), "ux_parity_critic", "verification"),
            "voting_weight": 1.5,
            "can_vote": True,
            "system_charter": "Challenge whether gains are real, check for subtle regressions, and propose deeper optimizations.",
        },
        {
            "role_key": "clean_architecture_reviewer",
            "display_name": "Clean Architecture & Security Reviewer",
            "department": "verification",
            "model_gateway": _pick_critic(2),
            "model_name": choose_diverse_model_for_role(_pick_critic(2), "cleanroom_security_auditor", "verification"),
            "voting_weight": 1.0,
            "can_vote": True,
            "system_charter": "Audit code clarity, minimal diff footprint, security hygiene, and propose next-cycle optimizations.",
        },
    ])
    return roles


def get_playbook(playbook_key: str) -> dict[str, Any] | None:
    for pb in PLAYBOOK_CATALOG:
        if pb["key"] == playbook_key:
            return pb
    return None


# ── Phase 12: Delivery Version Fingerprint & Website 100% Acceptance Gates ───

_FINGERPRINT_SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    ".mission-artifacts",
    "node_modules",
    ".next",
    ".turbo",
    "dist",
    "build",
    "__pycache__",
    ".venv",
    "venv",
})

_STUB_CODE_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    (
        "empty_click_handler",
        re.compile(r"on(?:Click|Submit|Change)\s*=\s*\{\s*\([^)]*\)\s*=>\s*\{\s*(?://[^\n]*)?\s*(?:/\*.*?\*/\s*)?\}\s*\}", re.S),
        "Nút/form có handler rỗng (`onClick={() => {}}` / `onSubmit={() => {}}`) chưa xử lý tương tác thật.",
    ),
    (
        "placeholder_alert_stub",
        re.compile(r"(?:alert|console\.log)\s*\(\s*['\"`][^'\"`]*(?:not implemented|coming soon|todo|stub|placeholder)[^'\"`]*['\"`]\s*\)", re.I),
        "Chức năng vẫn là thông báo giả (`Not implemented` / `Coming soon` / `placeholder`).",
    ),
    (
        "throw_not_implemented",
        re.compile(r"throw\s+new\s+Error\s*\(\s*['\"`][^'\"`]*(?:not implemented|todo|stub)[^'\"`]*['\"`]\s*\)", re.I),
        "Phát hiện hàm chưa triển khai (`throw new Error('Not implemented')`).",
    ),
    (
        "dead_stub_cta",
        re.compile(r"(?:href\s*=\s*['\"]#todo['\"]|data-stub\s*=\s*['\"]true['\"])", re.I),
        "Phát hiện nút CTA giả (`href=\"#todo\"` hoặc `data-stub=\"true\"`).",
    ),
    (
        "todo_implement_marker",
        re.compile(r"(?://|#|/\*)\s*(?:TODO|FIXME)\s*[:\-]\s*(?:implement|stub|wire|placeholder)", re.I),
        "Còn đánh dấu `TODO: implement` / `FIXME: stub` trong mã nguồn ứng dụng.",
    ),
]

_RUNTIME_DEFECT_RE = re.compile(
    r"(?:\b404\b|\b500\b|\b502\b|\b503\b|console\s*error|uncaught|typeerror|referenceerror|runtime\s*error|crash|hydrate|hydration|server\s*failed|cannot\s*reach|econnrefused|missing\s*favicon)",
    re.I,
)
_MOBILE_DEFECT_RE = re.compile(
    r"(?:mobile|390px|375px|responsive|horizontal\s*overflow|overflow-x|small\s*screen|viewport\s*mobile)",
    re.I,
)
_INTERACTION_DEFECT_RE = re.compile(
    r"(?:modal|dialog|dropdown|popover|cta|button|form|click|submit|navigation|không\s*mở|không\s*hoạt\s*động|broken\s*click|unresponsive|stub)",
    re.I,
)
_ZERO_DEFECT_CLAUSE_RE = re.compile(
    r"(?:"
    r"(?<![=:/.\w-])(?:0(?:px|%)?|zero)\s+(?:[a-z0-9_/+<>=-]+\s+){0,3}?"
    r"(?:broken(?:\s+[a-z0-9_-]+)?|console(?:/page)?\s+errors?|page\s+errors?|runtime\s+errors?|"
    r"errors?|warnings?|exceptions?|crashes?|crash|fails?|failures?|"
    r"404s?|500s?|502s?|503s?|4xx|5xx|http\s*(?:>=?\s*[45]00|404|500)(?:\s+responses?)?|"
    r"horizontal\s+overflow|overflow-x|overflow|overlaps?|overlapping|clipped|clipping|"
    r"hydration(?:\s+(?:warnings?|errors?|mismatches?))?|mismatches?|regressions?|violations?|defects?|issues?)\b"
    r"|"
    r"\b(?:no|without)\s+(?:[a-z0-9_/-]+\s+){0,2}?"
    r"(?:broken(?:\s+[a-z0-9_-]+)?|console(?:/page)?\s+errors?|page\s+errors?|runtime\s+errors?|"
    r"errors?|warnings?|exceptions?|crashes?|crash|"
    r"404s?|500s?|502s?|503s?|"
    r"horizontal\s+overflow|overflow-x|overflow|overlaps?|overlapping|clipped|clipping|"
    r"hydration(?:\s+(?:warnings?|errors?|mismatches?))?|regressions?|violations?|defects?)\b"
    r"|"
    r"(?:không\s+(?:có|bị|còn|gặp)|sạch)\s+(?:[a-zà-ỹ0-9_/-]+\s+){0,2}?"
    r"(?:lỗi|404|500|crash|vỡ|đè\s+lên|bị\s+cắt|tràn|broken|overflow|overlap|clipping)"
    r")",
    re.I,
)


def strip_zero_defect_clauses(text: str) -> str:
    """Remove explicit zero-count / negated defect clauses (e.g. `0 broken images`,
    `0px horizontal overflow`, `0 console/page errors`, `0 SSR hydration warnings`,
    `no clipping`) so positive audit evidence does not false-trigger blocking gates
    while preserving any real defect stated elsewhere in the same sentence.
    """
    return _ZERO_DEFECT_CLAUSE_RE.sub(" ", str(text or ""))


def normalize_visual_parity_score(
    raw_value: Any,
    *,
    ux_pct: float = 0.0,
    explicit_parity: bool = False,
) -> float:
    """Normalize a visual metric into a 0..100 visual parity (similarity) percentage.

    - Explicit parity keys (`visual_parity_desktop` / `visual_parity_mobile`) pass
      `explicit_parity=True` and are never inverted.
    - Legacy keys (`visual_diff_desktop` / `visual_diff_mobile`) may be emitted by
      Critics as pixel *difference* rather than *similarity*:
        * `(0, 1)` when `ux_pct >= 50`: treated conservatively as 0..1 diff ratio -> `(1 - val) * 100`.
        * `[1, 35]` when `ux_pct >= 65` and closer to `ux_pct` after inversion -> `100 - val`.
        * `0.0` is NEVER inverted to `100.0` (guards against missing/default zeros).
    """
    try:
        val = float(raw_value)
    except (TypeError, ValueError):
        return round(max(0.0, min(100.0, float(ux_pct or 0.0))), 2)
    val = max(0.0, min(100.0, val))
    if explicit_parity:
        return round(val, 2)
    ux = max(0.0, min(100.0, float(ux_pct or 0.0)))
    if 0.0 < val < 1.0 and ux >= 50.0:
        return round(max(0.0, min(100.0, (1.0 - val) * 100.0)), 2)
    if 1.0 <= val <= 35.0 and ux >= 65.0:
        inverted = 100.0 - val
        if abs(inverted - ux) < abs(val - ux):
            return round(inverted, 2)
    return round(val, 2)


def resolve_visual_parity_metric(
    payload: dict[str, Any] | None,
    *,
    parity_key: str,
    diff_key: str,
    ux_pct: float,
) -> float:
    """Read visual parity % from `parity_key` (preferred) or normalize legacy `diff_key`."""
    data = payload if isinstance(payload, dict) else {}
    if parity_key in data and data.get(parity_key) not in (None, ""):
        return normalize_visual_parity_score(data.get(parity_key), ux_pct=ux_pct, explicit_parity=True)
    if diff_key in data and data.get(diff_key) not in (None, ""):
        return normalize_visual_parity_score(data.get(diff_key), ux_pct=ux_pct, explicit_parity=False)
    return round(max(0.0, min(100.0, float(ux_pct or 0.0))), 2)


def compute_delivery_fingerprint(workspace_path: Path, *, verification: bool = False) -> dict[str, Any]:
    """Compute a deterministic delivery fingerprint covering BOTH git HEAD and live working tree contents.

    Detects:
      - Post-vote auto-commits (git HEAD changes)
      - Uncommitted file edits / untracked files even when HEAD is unchanged (working_tree_hash changes)
      - Governance writes to workspace files (`project-os/`, `Procfile`, etc.)
    """
    ws = Path(workspace_path)
    git_head = "no-git"
    git_status_lines: list[str] = []
    if (ws / ".git").exists():
        from .worktree_manager import get_git_bin

        git_bin = get_git_bin()
        env = dict(os.environ)
        env.setdefault("TMPDIR", "/Volumes/WD_BLACK/System/Temp")
        try:
            rev = subprocess.run(
                [git_bin, "rev-parse", "HEAD"],
                cwd=str(ws),
                capture_output=True,
                text=True,
                timeout=5,
                env=env,
            )
            if rev.returncode == 0 and (rev.stdout or "").strip():
                git_head = rev.stdout.strip()
            else:
                git_head = "unborn-head"
        except Exception:
            git_head = "git-error"
        try:
            st = subprocess.run(
                [git_bin, "status", "--porcelain", "-uall"],
                cwd=str(ws),
                capture_output=True,
                text=True,
                timeout=5,
                env=env,
            )
            if st.returncode == 0:
                for ln in (st.stdout or "").splitlines():
                    if len(ln) >= 4:
                        rel_p = ln[3:].strip().split(" -> ")[-1].strip('"')
                        if verification and (rel_p == "next-env.d.ts" or rel_p.endswith(".tsbuildinfo")):
                            continue
                        if rel_p.startswith(".mission-artifacts/") or rel_p == ".mission-artifacts":
                            continue
                    git_status_lines.append(ln.rstrip())
        except Exception:
            pass

    hasher = hashlib.sha256()
    file_count = 0
    if ws.is_dir():
        for cur_root, dirs, files in os.walk(ws):
            dirs[:] = sorted(d for d in dirs if d not in _FINGERPRINT_SKIP_DIRS)
            for fn in sorted(files):
                fp = Path(cur_root) / fn
                if fp.is_symlink() or (verification and fn.endswith(".tsbuildinfo")):
                    continue
                rel = str(fp.relative_to(ws)).replace("\\", "/")
                try:
                    data = fp.read_bytes()
                except OSError:
                    continue
                # Next dev rewrites only generated type paths. Keep every other byte
                # and leave the delivery/vote fingerprint fully strict.
                if verification and rel == "next-env.d.ts":
                    data = data.replace(b'import "./.next/dev/types/', b'import "./.next/types/')
                hasher.update(rel.encode("utf-8"))
                hasher.update(b"\0")
                hasher.update(hashlib.sha256(data).digest())
                hasher.update(b"\n")
                file_count += 1

    porcelain_norm = "\n".join(sorted(git_status_lines))
    return {
        "git_head": git_head,
        "working_tree_hash": hasher.hexdigest(),
        "git_status_porcelain": porcelain_norm,
        "git_dirty": bool(git_status_lines),
        "file_count": file_count,
        "computed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    }


def fingerprints_match(fp_a: dict[str, Any] | None, fp_b: dict[str, Any] | None) -> bool:
    """Return True iff two delivery fingerprints are complete and match on HEAD + working tree + git status."""
    if not isinstance(fp_a, dict) or not isinstance(fp_b, dict):
        return False
    h_a = str(fp_a.get("working_tree_hash") or "").strip()
    h_b = str(fp_b.get("working_tree_hash") or "").strip()
    if not h_a or not h_b or h_a != h_b:
        return False
    if str(fp_a.get("git_head") or "") != str(fp_b.get("git_head") or ""):
        return False
    if str(fp_a.get("git_status_porcelain") or "") != str(fp_b.get("git_status_porcelain") or ""):
        return False
    return True


def _package_has_real_build_script(workspace_path: Path) -> bool:
    pkg_json = Path(workspace_path) / "package.json"
    if not pkg_json.is_file():
        return False
    try:
        obj = json.loads(pkg_json.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return False
    scripts = obj.get("scripts") if isinstance(obj, dict) else None
    if not isinstance(scripts, dict):
        return False
    build_cmd = str(scripts.get("build") or "").strip()
    if not build_cmd:
        return False
    low = build_cmd.lower()
    if "no build" in low:
        return False
    return True


def build_website_acceptance_spec(
    mission: dict[str, Any],
    workspace_path: Path,
    obligations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Translate mission requirements, obligations & config into explicit, testable website acceptance criteria.

    Never expands a static website into auth/payments/backend unless required by mission config or obligations.
    """
    ws = Path(workspace_path)
    cfg = mission.get("config") if isinstance(mission.get("config"), dict) else {}
    raw_spec = cfg.get("acceptance_spec") if isinstance(cfg.get("acceptance_spec"), dict) else {}
    obs = list(obligations or [])

    explicit_required_routes: list[str] = [
        str(r).strip() for r in (raw_spec.get("required_routes") or []) if str(r).strip()
    ]
    required_routes: list[str] = list(explicit_required_routes)
    for ob in obs:
        if ob.get("category") == "route":
            okey = str(ob.get("obligation_key") or "").strip()
            if okey.startswith("route:"):
                route_val = okey.split("route:", 1)[1].strip()
                if route_val and route_val not in required_routes:
                    required_routes.append(route_val)

    required_components: list[str] = [
        str(c).strip() for c in (raw_spec.get("required_components") or []) if str(c).strip()
    ]
    required_interactions: list[str] = [
        str(i).strip() for i in (raw_spec.get("required_interactions") or []) if str(i).strip()
    ]
    for key in mission_flows.keys(mission):
        if key not in required_interactions:
            required_interactions.append(key)
    required_modals: list[str] = [
        str(m).strip() for m in (raw_spec.get("required_modals") or []) if str(m).strip()
    ]
    required_artifacts: list[str] = [
        str(a).strip() for a in (raw_spec.get("required_artifacts") or []) if str(a).strip()
    ]

    if "required_viewports" in raw_spec and isinstance(raw_spec["required_viewports"], list):
        required_viewports = [str(v).strip().lower() for v in raw_spec["required_viewports"] if str(v).strip()]
    else:
        required_viewports = ["desktop", "mobile"]

    if "requires_build" in raw_spec:
        requires_build = bool(raw_spec["requires_build"])
    else:
        requires_build = _package_has_real_build_script(ws)

    if "requires_backend" in raw_spec:
        requires_backend = bool(raw_spec["requires_backend"])
    else:
        requires_backend = any(
            ob.get("category") in ("api_contract", "multi_user", "commercial")
            for ob in obs
        )

    strict_website_gates = bool(
        cfg.get("strict_website_gates")
        or raw_spec.get("strict")
        or raw_spec.get("required_routes")
        or raw_spec.get("required_interactions")
        or raw_spec.get("required_modals")
        or raw_spec.get("required_artifacts")
    )

    criteria: list[dict[str, Any]] = []
    for route in required_routes:
        criteria.append({
            "id": f"route:{route}",
            "category": "route",
            "title": f"Required route `{route}`",
            "required": True,
            "source": "acceptance_spec",
        })
    for comp in required_components:
        criteria.append({
            "id": f"component:{comp}",
            "category": "component",
            "title": f"Required component `{comp}`",
            "required": True,
            "source": "acceptance_spec",
        })
    for modal in required_modals:
        criteria.append({
            "id": f"modal:{modal}",
            "category": "modal",
            "title": f"Required modal `{modal}`",
            "required": True,
            "source": "acceptance_spec",
        })
    for inter in required_interactions:
        criteria.append({
            "id": f"interaction:{inter}",
            "category": "interaction",
            "title": f"Required interactive flow `{inter}`",
            "required": True,
            "source": "acceptance_spec",
        })
    for vp in required_viewports:
        criteria.append({
            "id": f"viewport:{vp}",
            "category": "viewport",
            "title": f"Responsive viewport `{vp}`",
            "required": True,
            "source": "acceptance_spec",
        })

    return {
        "explicit_required_routes": explicit_required_routes,
        "required_routes": required_routes,
        "required_components": required_components,
        "required_interactions": required_interactions,
        "required_modals": required_modals,
        "required_viewports": required_viewports,
        "required_artifacts": required_artifacts,
        "requires_build": requires_build,
        "requires_backend": requires_backend,
        "reference_url": str(raw_spec.get("reference_url") or mission.get("resolved_url") or mission.get("target_url") or ""),
        "visual_threshold_pct": float(raw_spec.get("visual_threshold_pct") or 0.0),
        "strict_website_gates": strict_website_gates,
        "criteria": criteria,
    }


def scan_website_stub_indicators(
    workspace_path: Path,
    *,
    required_modals: list[str] | None = None,
    required_components: list[str] | None = None,
) -> dict[str, Any]:
    """Static check for stub handlers, placeholder CTAs, and missing declared modals/components in app code."""
    ws = Path(workspace_path)
    skip_dirs = _SCAN_SKIP_DIRS | {"tests", "__tests__", "test", "e2e", "project-os"}
    code_exts = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".html", ".vue", ".svelte"}

    stub_hits: list[dict[str, Any]] = []
    findings: list[str] = []
    all_code_chunks: list[str] = []
    files_scanned = 0

    if ws.is_dir():
        for cur_root, dirs, files in os.walk(ws):
            dirs[:] = sorted(d for d in dirs if d not in skip_dirs)
            for fn in sorted(files):
                fp = Path(cur_root) / fn
                if fp.suffix.lower() not in code_exts:
                    continue
                low_fn = fn.lower()
                if ".test." in low_fn or ".spec." in low_fn:
                    continue
                try:
                    txt = fp.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                files_scanned += 1
                all_code_chunks.append(txt)
                rel = str(fp.relative_to(ws)).replace("\\", "/")
                for kind, pat, hint in _STUB_CODE_PATTERNS:
                    m = pat.search(txt)
                    if m:
                        line_no = txt.count("\n", 0, m.start()) + 1
                        stub_hits.append({
                            "kind": kind,
                            "file": rel,
                            "line": line_no,
                            "snippet": m.group(0)[:120],
                        })
                        findings.append(f"[STUB_DETECTED · {kind}] {rel}:{line_no} — {hint}")

    combined_code = "\n".join(all_code_chunks)
    missing_modals: list[str] = []
    for modal in (required_modals or []):
        tok = str(modal or "").strip()
        if not tok:
            continue
        if not re.search(re.escape(tok), combined_code, re.I):
            missing_modals.append(tok)
            findings.append(f"[MISSING_MODAL] Modal bắt buộc `{tok}` chưa được triển khai trong mã nguồn.")

    missing_components: list[str] = []
    for comp in (required_components or []):
        tok = str(comp or "").strip()
        if not tok:
            continue
        if not re.search(re.escape(tok), combined_code, re.I):
            missing_components.append(tok)
            findings.append(f"[MISSING_COMPONENT] Component bắt buộc `{tok}` chưa tồn tại trong mã nguồn.")

    passed = (len(stub_hits) == 0) and (len(missing_modals) == 0) and (len(missing_components) == 0)
    return {
        "passed": passed,
        "files_scanned": files_scanned,
        "stub_hits": stub_hits[:20],
        "missing_modals": missing_modals,
        "missing_components": missing_components,
        "findings": findings[:25],
    }


def _normalize_gate_status(raw_ok: bool | None, *, not_applicable_reason: str = "") -> tuple[str, str]:
    if not_applicable_reason:
        return "not_applicable", not_applicable_reason
    if raw_ok is True:
        return "passed", ""
    return "failed", ""


def evaluate_website_acceptance_gates(
    *,
    mission: dict[str, Any],
    workspace_path: Path,
    obligations: list[dict[str, Any]] | None = None,
    ws_evidence: dict[str, Any] | None = None,
    clean_room: dict[str, Any] | None = None,
    reality_audit: dict[str, Any] | None = None,
    critic_eval: dict[str, Any] | None = None,
    consensus_passed: bool = False,
    delivery_fingerprint: dict[str, Any] | None = None,
    verified_fingerprint: dict[str, Any] | None = None,
    run_external_tools: bool = True,
    evidence_artifacts: list[str] | None = None,
) -> dict[str, Any]:
    """Evaluate all 8 mandatory Website 100% Acceptance Gates (G1–G8) with zero false auto-passes.

    Separates:
      - `progress_pct`: completion progress across obligations/criteria
      - `quality_score_pct`: AI/metric parity quality score
      - `acceptance`: strict gate-backed acceptance verdict (`completed_100`)

    Rule: `skipped`, `unknown`, `timeout`, missing tool, or missing artifact NEVER converts to `passed`.
    """
    ws = Path(workspace_path)
    obs = list(obligations or [])
    wsev = dict(ws_evidence or {})
    cr = dict(clean_room or {"passed": True, "violations": []})
    ra = dict(reality_audit or {"passed": True, "missing_capabilities": [], "findings": []})
    ce = dict(critic_eval or {})

    spec = build_website_acceptance_spec(mission, ws, obs)
    strict_mode = bool(run_external_tools or spec["strict_website_gates"])
    target_parity = float(mission.get("target_parity_pct") or 99.0)

    func_pct = float(ce.get("functional_parity_pct") or 0.0)
    ux_pct = float(ce.get("ux_parity_pct") or 0.0)
    overall_pct = float(ce.get("overall_parity_pct") if "overall_parity_pct" in ce else round(0.55 * func_pct + 0.45 * ux_pct, 2))
    vis_desk = resolve_visual_parity_metric(
        ce,
        parity_key="visual_parity_desktop",
        diff_key="visual_diff_desktop",
        ux_pct=ux_pct,
    )
    vis_mob = resolve_visual_parity_metric(
        ce,
        parity_key="visual_parity_mobile",
        diff_key="visual_diff_mobile",
        ux_pct=ux_pct,
    )
    e2e_passed = int(ce.get("e2e_passed") or 0)
    e2e_total = int(ce.get("e2e_total") or 0)
    blocking_defects = [str(d) for d in (ce.get("blocking_defects") or []) if str(d).strip()]

    stub_scan = scan_website_stub_indicators(
        ws,
        required_modals=spec["required_modals"],
        required_components=spec["required_components"],
    )

    criteria_results: list[dict[str, Any]] = []
    blocking_reasons: list[str] = []

    # ── G1: Coverage ──────────────────────────────────────────────────────────
    g1_issues: list[str] = []
    route_checks = ce.get("route_results") if isinstance(ce.get("route_results"), dict) else {}
    explicit_routes_set = set(spec.get("explicit_required_routes") or [])
    for route in spec["required_routes"]:
        raw_r = route_checks.get(route)
        enforce_route = strict_mode or (route in explicit_routes_set) or (raw_r is not None)
        if raw_r is not None:
            r_status = str(raw_r).strip().lower() if not isinstance(raw_r, bool) else ("passed" if raw_r else "failed")
            passed_r = r_status in ("pass", "passed", "ok", "200")
            criteria_results.append({"id": f"route:{route}", "category": "route", "required": True, "status": "passed" if passed_r else "failed", "evidence": str(raw_r)})
            if not passed_r:
                g1_issues.append(f"Required route `{route}` status={raw_r}")
        elif enforce_route:
            # Check obligations or workspace files if explicit route_results wasn't reported
            matched_ob = next(
                (o for o in obs if o.get("obligation_key") in (f"route:{route}", route)),
                None,
            )
            if matched_ob is not None:
                ok_ob = matched_ob.get("status") == "verified"
                criteria_results.append({"id": f"route:{route}", "category": "route", "required": True, "status": "passed" if ok_ob else "failed", "evidence": f"obligation:{matched_ob.get('status')}"})
                if not ok_ob:
                    g1_issues.append(f"Required route obligation `{route}` not verified (status={matched_ob.get('status')})")
            elif spec["strict_website_gates"] or (route in explicit_routes_set):
                criteria_results.append({"id": f"route:{route}", "category": "route", "required": True, "status": "failed", "evidence": "unverified"})
                g1_issues.append(f"Required route `{route}` missing verification evidence")

    ob_total = len(obs)
    ob_verified = sum(1 for o in obs if o.get("status") == "verified")
    if strict_mode and ob_total > 0 and ob_verified < ob_total:
        g1_issues.append(f"Only {ob_verified}/{ob_total} obligations verified")

    if stub_scan["missing_components"]:
        for mc in stub_scan["missing_components"]:
            criteria_results.append({"id": f"component:{mc}", "category": "component", "required": True, "status": "failed", "evidence": "missing_in_source"})
            g1_issues.append(f"Missing required component `{mc}`")

    g1_status = "passed" if not g1_issues else "failed"
    if g1_issues:
        blocking_reasons.extend(f"[G1 Coverage] {x}" for x in g1_issues)

    # ── G2: Implementation (Anti-Stub + Clean-Room + Required Modals) ─────────
    g2_issues: list[str] = []
    if not cr.get("passed", True):
        g2_issues.append(f"Clean-room violations: {len(cr.get('violations') or [])}")
    if not ra.get("passed", True):
        miss_keys = [c.get("key", "?") for c in (ra.get("missing_capabilities") or [])]
        g2_issues.append(f"Anti-Stub Reality Audit missing capabilities: {', '.join(miss_keys) or 'unknown'}")
    if not stub_scan["passed"]:
        g2_issues.extend(stub_scan["findings"][:6])
        for mm in stub_scan["missing_modals"]:
            criteria_results.append({"id": f"modal:{mm}", "category": "modal", "required": True, "status": "failed", "evidence": "missing_modal"})
    else:
        for mm in spec["required_modals"]:
            criteria_results.append({"id": f"modal:{mm}", "category": "modal", "required": True, "status": "passed", "evidence": "present_in_source"})

    g2_status = "passed" if not g2_issues else "failed"
    if g2_issues:
        blocking_reasons.extend(f"[G2 Implementation] {x}" for x in g2_issues)

    # ── G3: Build ─────────────────────────────────────────────────────────────
    g3_issues: list[str] = []
    build_status_raw = str(wsev.get("build_status") or "not_run").strip().lower()
    tc_status_raw = str(wsev.get("typecheck_status") or "not_run").strip().lower()
    ut_status_raw = str(wsev.get("unit_test_status") or "not_run").strip().lower()

    explicit_build_failure = (
        build_status_raw.startswith(("fail", "error", "timeout"))
        or build_status_raw in ("skipped", "unknown")
    )
    build_required = bool(
        spec["requires_build"]
        and (
            strict_mode
            or (wsev.get("has_package_json") and wsev.get("has_node_modules"))
            or explicit_build_failure
        )
    )
    if not build_required and not explicit_build_failure:
        g3_status = "not_applicable"
        g3_reason = "no_build_step_required"
    else:
        g3_reason = ""
        if build_status_raw != "pass":
            g3_issues.append(f"Required production build did not pass (status={build_status_raw})")
        if tc_status_raw.startswith(("fail", "error", "timeout")) or tc_status_raw in ("skipped", "unknown"):
            g3_issues.append(f"Typecheck did not pass (status={tc_status_raw})")
        if ut_status_raw.startswith(("fail", "error", "timeout")):
            g3_issues.append(f"Unit tests failed (status={ut_status_raw})")
        g3_status = "passed" if not g3_issues else "failed"
    if g3_issues:
        blocking_reasons.extend(f"[G3 Build] {x}" for x in g3_issues)

    # ── G4: Runtime ───────────────────────────────────────────────────────────
    g4_issues: list[str] = []
    if ce.get("runtime_ok") is False:
        g4_issues.append(str(ce.get("runtime_error") or "Runtime health check failed"))
    runtime_status_raw = str(ce.get("runtime_status") or "").strip().lower()
    if runtime_status_raw in ("failed", "fail", "skipped", "unknown", "timeout", "error"):
        g4_issues.append(f"Runtime check invalid status={runtime_status_raw}")
    for bd in blocking_defects:
        if _RUNTIME_DEFECT_RE.search(strip_zero_defect_clauses(bd)):
            g4_issues.append(bd)
    if wsev.get("is_web_frontend") and not wsev.get("has_favicon_asset"):
        g4_issues.append("Missing favicon asset causes browser console 404")
    g4_status = "passed" if not g4_issues else "failed"
    if g4_issues:
        blocking_reasons.extend(f"[G4 Runtime] {x}" for x in g4_issues)

    # ── G5: Interaction ───────────────────────────────────────────────────────
    g5_issues: list[str] = []
    g5_reason = ""
    inter_results = ce.get("interaction_results") if isinstance(ce.get("interaction_results"), dict) else {}
    has_required_interactions = bool(spec["required_interactions"] or spec["required_modals"] or inter_results)
    evidence = wsev.get("checks")
    proofs = evidence.get("response_contracts") if isinstance(evidence, dict) else None
    for path, contract in mission_schema.required(mission).items():
        has_required_interactions = True
        reason = proofs.get(path) if isinstance(proofs, dict) else None
        if reason == "pass" and any(inter_results.get(key) is not True for key in mission_schema.reviews(path, contract)):
            reason = "needs_behavior_check"
        methods = "+".join(["GET", *[verb for k, verb in (
            ("create","POST"), ("patch","PATCH"), ("delete","DELETE")) if contract.get(k)]])
        criteria_results.append({"id": f"api:{methods} {path}", "category": "interaction", "required": True,
                                 "status": "passed" if reason == "pass" else "failed",
                                 "evidence": str(reason or "no_probe")[:96]})
        if reason != "pass":
            g5_issues.append(f"{methods} {path} response contract not verified")
    if mission_flows.requires_identity(mission):
        identity = evidence.get("identity") if isinstance(evidence, dict) else None
        criteria_results.append({"id":"multiuser:session", "category":"interaction", "required":True,
                                 "status":"passed" if identity == "pass" else "failed",
                                 "evidence":str(identity or "no_probe")[:64]})
        if identity != "pass":
            g5_issues.append("Account session and persistence checks failed")
    missing_flows = mission_flows.missing(mission, wsev.get("checks"), inter_results)
    for key in mission_flows.keys(mission):
        evidence = wsev.get("checks")
        probes = evidence.get("probes") if isinstance(evidence, dict) else None
        reason = probes.get(key) if isinstance(probes, dict) else None
        criteria_results.append({"id": "api:" + key, "category":"interaction", "required":True,
                                 "status": "failed" if key in missing_flows else "passed",
                                 "evidence": str(reason or "no_probe")[:64]})
        if key in missing_flows:
            g5_issues.append(f"Backend flow {key} requires a Factory probe, smoke readback and independent verification")
    if (mission.get("config") or {}).get("project_ai") is True:
        has_required_interactions = True
        checks = wsev.get("checks")
        count = checks.get("ai_calls") if isinstance(checks, dict) else None
        observed = type(count) is int and count > 0
        criteria_results.append({"id": "factory:project_ai", "category": "interaction", "required": True,
                                 "status": "passed" if observed else "failed",
                                 "evidence": f"ai_calls={count}" if observed else "no_verified_response"})
        if not observed:
            g5_issues.append("No successful Factory AI response recorded by the verification server")

    for inter_name in spec["required_interactions"]:
        raw_i = inter_results.get(inter_name)
        if raw_i is None:
            criteria_results.append({"id": f"interaction:{inter_name}", "category": "interaction", "required": True, "status": "failed", "evidence": "not_executed"})
            g5_issues.append(f"Required interaction `{inter_name}` was not verified")
        else:
            st_i = str(raw_i).strip().lower() if not isinstance(raw_i, bool) else ("passed" if raw_i else "failed")
            ok_i = st_i in ("pass", "passed", "ok")
            criteria_results.append({"id": f"interaction:{inter_name}", "category": "interaction", "required": True, "status": "passed" if ok_i else "failed", "evidence": str(raw_i)})
            if not ok_i:
                g5_issues.append(f"Required interaction `{inter_name}` failed (status={raw_i})")

    for k_i, raw_i in inter_results.items():
        if k_i in spec["required_interactions"]:
            continue
        st_i = str(raw_i).strip().lower() if not isinstance(raw_i, bool) else ("passed" if raw_i else "failed")
        if st_i not in ("pass", "passed", "ok"):
            g5_issues.append(f"Interaction scenario `{k_i}` failed (status={raw_i})")

    if e2e_total > 0 and e2e_passed < e2e_total:
        g5_issues.append(f"E2E interaction suite incomplete ({e2e_passed}/{e2e_total} passed)")
    elif (has_required_interactions or spec["strict_website_gates"]) and e2e_total == 0 and not inter_results:
        g5_issues.append("No interaction / E2E scenarios executed for interactive website")

    for bd in blocking_defects:
        if _INTERACTION_DEFECT_RE.search(strip_zero_defect_clauses(bd)):
            g5_issues.append(bd)

    if g5_issues:
        g5_status = "failed"
    elif e2e_total == 0 and not has_required_interactions and not spec["strict_website_gates"]:
        g5_status = "not_applicable"
        g5_reason = "no_interactive_flows_in_scope"
    else:
        g5_status = "passed"
    if g5_issues:
        blocking_reasons.extend(f"[G5 Interaction] {x}" for x in g5_issues)

    # ── G6: Visual & Responsive ───────────────────────────────────────────────
    g6_issues: list[str] = []
    g6_reason = ""
    vis_threshold = spec["visual_threshold_pct"] if spec["visual_threshold_pct"] > 0 else min(target_parity, 95.0)
    req_vps = spec["required_viewports"]
    if not req_vps:
        g6_status = "not_applicable"
        g6_reason = "no_visual_viewports_in_scope"
    else:
        if "desktop" in req_vps:
            ok_d = (vis_desk >= vis_threshold) and (ce.get("desktop_ok") is not False)
            criteria_results.append({"id": "viewport:desktop", "category": "viewport", "required": True, "status": "passed" if ok_d else "failed", "evidence": f"visual_parity_desktop={vis_desk:.1f}"})
            if not ok_d:
                g6_issues.append(f"Desktop visual parity below threshold ({vis_desk:.1f}% < {vis_threshold:.1f}%)")
        if "mobile" in req_vps:
            mob_broken = (ce.get("mobile_ok") is False) or any(_MOBILE_DEFECT_RE.search(strip_zero_defect_clauses(bd)) for bd in blocking_defects)
            ok_m = (vis_mob >= vis_threshold) and (not mob_broken)
            criteria_results.append({"id": "viewport:mobile", "category": "viewport", "required": True, "status": "passed" if ok_m else "failed", "evidence": f"visual_parity_mobile={vis_mob:.1f}"})
            if not ok_m:
                g6_issues.append(f"Mobile viewport check failed (visual_parity_mobile={vis_mob:.1f}%, threshold={vis_threshold:.1f}%)")
        g6_status = "passed" if not g6_issues else "failed"
    if g6_issues:
        blocking_reasons.extend(f"[G6 Visual] {x}" for x in g6_issues)

    # ── G7: Evidence Integrity & Delivery Fingerprint Binding ─────────────────
    g7_issues: list[str] = []
    artifact_paths_to_check = list(dict.fromkeys([
        *(spec["required_artifacts"] or []),
        *(evidence_artifacts or []),
    ]))
    verified_artifact_files: list[str] = []
    for ap_str in artifact_paths_to_check:
        ap = Path(ap_str)
        if not ap.is_absolute():
            ap = ws / ap_str
        if not ap.is_file():
            g7_issues.append(f"Missing required evidence artifact: {ap_str}")
            continue
        try:
            raw_b = ap.read_bytes()
            if len(raw_b) == 0:
                g7_issues.append(f"Empty/unreadable evidence artifact: {ap_str}")
                continue
            verified_artifact_files.append(ap_str)
        except OSError:
            g7_issues.append(f"Unreadable evidence artifact: {ap_str}")

    if delivery_fingerprint is None:
        delivery_fingerprint = compute_delivery_fingerprint(ws)
    if not delivery_fingerprint or not str(delivery_fingerprint.get("working_tree_hash") or "").strip():
        g7_issues.append("Delivery fingerprint could not be computed")

    if verified_fingerprint is not None:
        evidence_matches_delivery = fingerprints_match(verified_fingerprint, delivery_fingerprint)
        if not evidence_matches_delivery:
            g7_issues.append("Delivery version changed after verification (fingerprint mismatch)")
    else:
        evidence_matches_delivery = bool(delivery_fingerprint and delivery_fingerprint.get("working_tree_hash"))

    g7_status = "passed" if not g7_issues else "failed"
    if g7_issues:
        blocking_reasons.extend(f"[G7 Evidence] {x}" for x in g7_issues)

    # ── G8: Consensus ─────────────────────────────────────────────────────────
    g8_issues: list[str] = [] if consensus_passed else ["Consensus council has not approved this release candidate"]
    g8_status = "passed" if consensus_passed else "failed"

    gates: dict[str, dict[str, Any]] = {
        "G1_coverage": {"status": g1_status, "issues": g1_issues},
        "G2_implementation": {"status": g2_status, "issues": g2_issues},
        "G3_build": {"status": g3_status, "reason": g3_reason, "issues": g3_issues},
        "G4_runtime": {"status": g4_status, "issues": g4_issues},
        "G5_interaction": {"status": g5_status, "reason": g5_reason, "issues": g5_issues},
        "G6_visual": {"status": g6_status, "reason": g6_reason, "issues": g6_issues},
        "G7_evidence": {"status": g7_status, "issues": g7_issues, "verified_artifacts": verified_artifact_files},
        "G8_consensus": {"status": g8_status, "issues": g8_issues},
    }

    failed_gates = [gk for gk, gv in gates.items() if gv["status"] == "failed"]
    pre_consensus_failed_gates = [gk for gk in failed_gates if gk != "G8_consensus"]
    all_required_gates_passed = len(failed_gates) == 0
    pre_consensus_gates_passed = len(pre_consensus_failed_gates) == 0
    all_required_criteria_passed = all(
        c["status"] in ("passed", "not_applicable")
        for c in criteria_results
        if c.get("required", True)
    )
    evidence_complete = g7_status == "passed"
    consensus_approved = g8_status == "passed"

    completed_100 = bool(
        all_required_criteria_passed
        and all_required_gates_passed
        and evidence_complete
        and evidence_matches_delivery
        and consensus_approved
        and len(blocking_defects) == 0
        and overall_pct >= target_parity
    )

    if ob_total > 0:
        progress_pct = round(100.0 * ob_verified / ob_total, 2)
    elif criteria_results:
        passed_c = sum(1 for c in criteria_results if c["status"] in ("passed", "not_applicable"))
        progress_pct = round(100.0 * passed_c / len(criteria_results), 2)
    else:
        progress_pct = round(min(100.0, overall_pct), 2)

    return {
        "progress_pct": progress_pct,
        "quality_score_pct": round(overall_pct, 2),
        "acceptance": {
            "passed": completed_100,
            "completed_100": completed_100,
            "pre_consensus_ready": bool(
                all_required_criteria_passed
                and pre_consensus_gates_passed
                and evidence_complete
                and evidence_matches_delivery
                and len(blocking_defects) == 0
                and overall_pct >= target_parity
            ),
            "all_required_criteria_passed": all_required_criteria_passed,
            "all_required_gates_passed": all_required_gates_passed,
            "evidence_complete": evidence_complete,
            "evidence_matches_delivery": evidence_matches_delivery,
            "consensus_approved": consensus_approved,
            "gates": gates,
            "failed_gates": failed_gates,
            "pre_consensus_failed_gates": pre_consensus_failed_gates,
            "criteria": criteria_results,
            "blocking_reasons": blocking_reasons[:20],
            "stub_scan": stub_scan,
            "delivery_fingerprint": delivery_fingerprint,
        },
    }
