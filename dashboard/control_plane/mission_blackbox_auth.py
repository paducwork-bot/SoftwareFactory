"""Black-Box Auto-Login Integration Adapter for Long-Horizon Mission Control.

Bridges `shared/libs/web-qa` (`BlackBoxWebQAFlow` — pure URL-only Chrome CDP recon,
session reuse, credential vault, synthetic signup + 3-tier Gmail OTP/activation link
fetching, and Google/Gmail OAuth) into SoftwareFactory's Long-Horizon Mission Control
Preflight, Discovery REA, and Session Recovery lifecycle.

Hard Safety & Boundary Invariants:
  - URL-only input (`http://` or `https://`); `BlackBoxWebQAFlow` artifacts ALWAYS live
    under `<SF_ROOT>/assessments/web-qa/...` — NEVER inside `<SF_ROOT>/projects/`.
  - NEVER bypasses CAPTCHA / Turnstile / reCAPTCHA / hCaptcha / Google 2FA challenges;
    stops cleanly with structured `BLOCKED` handoff metadata.
  - NEVER persists plaintext passwords into SQLite `missions.config_json`, `preflight_json`,
    `mission_events`, or HTTP JSON responses (explicit credentials go exclusively into
    the gitignored `0600` `AccountVault` at `shared/credentials/web-qa-accounts.json`).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from . import mission_schema

_VALID_AUTH_PROVIDERS = frozenset({"auto", "email", "google"})
_VALID_MAIL_SOURCES = frozenset({"auto", "gmail-cli", "imap", "chrome-gmail", "none"})


def _ensure_web_qa_paths(sf_root: Path) -> Path:
    root = Path(sf_root).resolve()
    project_src = root / "projects" / "automation" / "blackbox-login" / "src"
    web_qa_dir = root / "shared" / "libs" / "web-qa"
    scripts_dir = root / "scripts"
    # Insert scripts/web_qa first, then project_src at index 0 so local canonical project always wins
    for p in (scripts_dir, web_qa_dir, project_src):
        ps = str(p)
        if p.is_dir():
            if ps in sys.path:
                sys.path.remove(ps)
            sys.path.insert(0, ps)
    return project_src if (project_src / "blackbox_login").is_dir() else web_qa_dir


def _import_web_qa(sf_root: Path) -> Any:
    _ensure_web_qa_paths(sf_root)
    # Also try canonical SoftwareFactory root if running inside a temp test workspace
    default_root = Path(__file__).resolve().parent.parent.parent
    _ensure_web_qa_paths(default_root)
    import web_qa  # type: ignore[import-not-found]

    return web_qa


def inspect_blackbox_login_readiness(
    sf_root: Path,
    *,
    probe_gmail_cli: bool = False,
) -> dict[str, Any]:
    """Fast, non-intrusive readiness check for Black-Box Login toolchain (never opens Chrome)."""
    root = Path(sf_root).resolve()
    canonical_root = Path(__file__).resolve().parent.parent.parent
    local_proj = (
        root / "projects" / "automation" / "blackbox-login"
        if (root / "projects" / "automation" / "blackbox-login" / "src" / "blackbox_login").is_dir()
        else canonical_root / "projects" / "automation" / "blackbox-login"
    )
    lib_dir = (
        local_proj
        if (local_proj / "src" / "blackbox_login").is_dir()
        else (
            root / "shared" / "libs" / "web-qa"
            if (root / "shared" / "libs" / "web-qa" / "web_qa").is_dir()
            else canonical_root / "shared" / "libs" / "web-qa"
        )
    )
    try:
        wqa = _import_web_qa(root)
    except ModuleNotFoundError as exc:
        return {
            "installed": False,
            "source": "missing",
            "error_kind": "missing_package",
            "path": str(lib_dir),
            "version": "",
            "error": str(exc)[:200],
            "default_profile": "shared",
            "gmail_cli_binary": False,
            "imap_configured": False,
            "default_email_base": "",
            "mail_ready": False,
            "vault_accounts_count": 0,
        }
    except Exception as exc:
        return {
            "installed": False,
            "source": "error",
            "error_kind": "import_error",
            "path": str(lib_dir),
            "version": "",
            "error": str(exc)[:200],
            "default_profile": "shared",
            "gmail_cli_binary": False,
            "imap_configured": False,
            "default_email_base": "",
            "mail_ready": False,
            "vault_accounts_count": 0,
        }

    default_profile = "shared"
    try:
        default_profile = str(wqa.resolve_default_qa_profile(root) or "shared")
    except Exception:
        default_profile = "shared"

    mail_cfg: dict[str, Any] = {}
    try:
        mail_cfg = wqa.load_mail_config(root) or {}
    except Exception:
        mail_cfg = {}

    gmail_bin = bool(shutil.which("gmail"))
    imap_email = os.environ.get("SF_WEBQA_IMAP_EMAIL") or str(mail_cfg.get("imap_email") or "")
    imap_pwd = os.environ.get("SF_WEBQA_IMAP_APP_PASSWORD") or str(mail_cfg.get("imap_app_password") or "")
    imap_configured = bool(imap_email and imap_pwd)
    chrome_gmail_profile = str(mail_cfg.get("chrome_gmail_profile") or "")

    sf_gmail_email = ""
    sf_gmail_oauth_ready = False
    try:
        from web_qa.mail_verifier import _detect_sf_gmail_connector

        sf_gm = _detect_sf_gmail_connector(root)
        sf_gmail_email = str(sf_gm.get("email") or "").strip()
        sf_gmail_oauth_ready = bool(sf_gm.get("oauth_ready"))
    except Exception:
        pass

    default_email_base = (
        os.environ.get("SF_WEBQA_EMAIL_BASE", "").strip()
        or os.environ.get("SF_WEBQA_GMAIL_ACCOUNT", "").strip()
        or str(mail_cfg.get("gmail_email") or mail_cfg.get("imap_email") or "").strip()
        or sf_gmail_email
    )
    gmail_cli_ready = False
    if probe_gmail_cli and gmail_bin:
        try:
            cli_info = wqa.detect_gmail_cli_account()
            gmail_cli_ready = bool(cli_info.get("available"))
            if not default_email_base and cli_info.get("email"):
                default_email_base = str(cli_info["email"]).strip()
        except Exception:
            gmail_cli_ready = False

    vault_count = 0
    try:
        vault = wqa.AccountVault(sf_root=root)
        vault_count = len(vault.list_accounts(include_secrets=False))
    except Exception:
        vault_count = 0

    mail_ready = bool(
        sf_gmail_oauth_ready
        or gmail_cli_ready
        or gmail_bin
        or imap_configured
        or chrome_gmail_profile
        or default_email_base
    )
    return {
        "installed": True,
        "source": str(getattr(wqa, "_BLACKBOX_SOURCE", "local_project")),
        "error_kind": "",
        "path": str(lib_dir),
        "version": "cdp+otp+oauth",
        "default_profile": default_profile,
        "sf_gmail_oauth_ready": sf_gmail_oauth_ready,
        "gmail_cli_binary": gmail_bin,
        "gmail_cli_ready": gmail_cli_ready,
        "imap_configured": imap_configured,
        "chrome_gmail_profile": chrome_gmail_profile,
        "default_email_base": default_email_base,
        "mail_ready": mail_ready,
        "vault_accounts_count": vault_count,
    }


def sanitize_mission_auth_config(
    sf_root: Path,
    target_url: str,
    config: dict[str, Any] | None,
) -> dict[str, Any]:
    """Normalize Blackbox Login mission config and move any explicit password into 0600 AccountVault.

    Guarantees that NO plaintext password is ever stored in SQLite `missions.config_json`.
    """
    cfg = dict(config or {})

    # Extract and ALWAYS strip ALL raw password / TOTP secret keys (avoid short-circuit `or` skipping later pops)
    popped_pwds = [cfg.pop(k, "") for k in ("blackbox_password", "password")]
    raw_password = next((str(v).strip() for v in popped_pwds if str(v or "").strip()), "")
    popped_totps = [cfg.pop(k, "") for k in ("blackbox_totp_secret", "totp_secret", "blackbox_totp_uri", "totp_uri")]
    raw_totp_secret = next((str(v).strip() for v in popped_totps if str(v or "").strip()), "")
    raw_email = str(cfg.get("blackbox_email") or cfg.pop("email", "") or "").strip()

    auto_bb = cfg.get("auto_blackbox_login", True)
    cfg["auto_blackbox_login"] = bool(auto_bb)

    provider = str(cfg.get("blackbox_auth_provider") or "auto").strip().lower()
    if provider not in _VALID_AUTH_PROVIDERS:
        provider = "auto"
    cfg["blackbox_auth_provider"] = provider

    mail_source = str(cfg.get("blackbox_mail_source") or "auto").strip().lower()
    if mail_source not in _VALID_MAIL_SOURCES:
        mail_source = "auto"
    cfg["blackbox_mail_source"] = mail_source

    gmail_acct = str(cfg.get("blackbox_gmail_account") or "").strip()
    if gmail_acct:
        cfg["blackbox_gmail_account"] = gmail_acct
    else:
        cfg.pop("blackbox_gmail_account", None)

    if raw_email:
        cfg["blackbox_email"] = raw_email
    else:
        cfg.pop("blackbox_email", None)

    cfg["blackbox_auto_register"] = bool(cfg.get("blackbox_auto_register", True))
    cfg["blackbox_auto_onboarding"] = bool(cfg.get("blackbox_auto_onboarding", True))
    cfg["blackbox_keep_open"] = bool(cfg.get("blackbox_keep_open", True))
    cfg["blackbox_totp_trust_device"] = bool(cfg.get("blackbox_totp_trust_device", False))
    if isinstance(cfg.get("blackbox_onboarding_profile"), dict):
        cfg["blackbox_onboarding_profile"] = {
            str(k).strip(): str(v).strip()[:160]
            for k, v in cfg["blackbox_onboarding_profile"].items()
            if str(k).strip() and str(v or "").strip()
        }

    if raw_email and target_url and (raw_password or raw_totp_secret):
        try:
            wqa = _import_web_qa(sf_root)
            _, origin, _ = wqa.validate_target_url(target_url)
            vault = wqa.AccountVault(sf_root=Path(sf_root).resolve())
            if raw_password:
                acct_payload: dict[str, Any] = {
                    "origin": origin,
                    "email": raw_email,
                    "username": str(cfg.get("blackbox_username") or raw_email),
                    "password": raw_password,
                    "synthetic": False,
                    "status": "active",
                    "note": "mission_explicit",
                }
                if raw_totp_secret:
                    acct_payload["totp_secret"] = raw_totp_secret
                vault.save_account(origin, acct_payload)
                cfg["blackbox_credentials_in_vault"] = True
                if raw_totp_secret:
                    cfg["blackbox_totp_in_vault"] = True
            elif raw_totp_secret:
                if vault.update_totp(origin, raw_email, raw_totp_secret, create_if_missing=True):
                    cfg["blackbox_totp_in_vault"] = True
        except Exception:
            # Even if vault save fails, never re-insert raw_password/raw_totp_secret into config_json
            pass

    return cfg


_AUTH_OR_ONBOARD_PATH_RE = re.compile(
    r"/(login|signin|sign-in|register|signup|sign-up|auth|verify|onboard|onboarding|setup|welcome|get-started|getting-started|wizard|create-workspace|create-org|create-brand|khoi-tao|thiet-lap)(?:/|$)",
    re.IGNORECASE,
)


def is_auth_or_onboarding_url(url: str) -> bool:
    """Return True if `url` points to a login, signup, or onboarding/setup route rather than the main app."""
    try:
        path = urllib.parse.urlparse(str(url or "")).path or "/"
    except Exception:
        return False
    return bool(_AUTH_OR_ONBOARD_PATH_RE.search(path))


def get_cdp_target_url(
    chrome_debug_port: int,
    target_url: str,
    *,
    timeout: float = 1.5,
) -> str:
    """Return the live URL of an open Chrome CDP page tab on `chrome_debug_port` matching `target_url`'s host, else ''."""
    try:
        host = (urllib.parse.urlparse(target_url).hostname or "").lower()
        if not host:
            return ""
        list_url = f"http://127.0.0.1:{int(chrome_debug_port)}/json/list"
        with urllib.request.urlopen(list_url, timeout=timeout) as resp:
            items = json.loads(resp.read().decode("utf-8", errors="replace"))
        if not isinstance(items, list):
            return ""
        for item in items:
            if not isinstance(item, dict) or item.get("type") != "page":
                continue
            tab_url = str(item.get("url") or "").strip()
            if host in tab_url.lower():
                return tab_url
        return ""
    except Exception:
        return ""


def check_cdp_target_open(
    chrome_debug_port: int,
    target_url: str,
    *,
    timeout: float = 1.5,
) -> bool:
    """Return True if an open Chrome CDP page tab on `chrome_debug_port` is currently on `target_url`'s host."""
    return bool(get_cdp_target_url(chrome_debug_port, target_url, timeout=timeout))


def _infer_auth_method(report: dict[str, Any]) -> str:
    summary = report.get("summary") or {}
    outcome = str(summary.get("auth_outcome") or "")
    if outcome == "public_no_auth_needed":
        return "public"
    if outcome == "reused_session":
        return "session_reuse"

    steps = report.get("steps") or []
    used_google = any(s.get("phase") == "google_oauth" and s.get("status") == "ok" for s in steps)
    if used_google:
        return "google_oauth"
    used_mail = any(
        s.get("action") in ("received_mail_verification", "fill_otp_from_mail", "open_verify_link")
        and s.get("status") == "ok"
        for s in steps
    )
    used_signup = any(s.get("phase") == "signup" and s.get("status") == "ok" for s in steps)
    if used_signup and used_mail:
        return "auto_signup_otp"
    if used_signup:
        return "auto_signup"
    used_totp = bool(summary.get("totp_2fa_used")) or any(
        s.get("action") in ("fill_totp_2fa", "interactive_totp_2fa") and s.get("status") == "ok"
        for s in steps
    )
    used_login = any(s.get("phase") == "login" and s.get("action") == "verify_login" and s.get("status") == "ok" for s in steps)
    if used_login and used_totp:
        return "email_password_2fa"
    if used_login:
        return "email_password"
    if summary.get("authenticated"):
        return "authenticated"
    return "unknown"


def _infer_blocker_kind(blockers: list[dict[str, Any]]) -> str:
    for b in blockers or []:
        code = str(b.get("code") or "").lower()
        msg = str(b.get("message") or "").lower()
        if "captcha" in code or "captcha" in msg or "turnstile" in msg:
            return "captcha_handoff"
    return "chrome_login"


def build_mission_auth_instructions(
    *,
    chrome_profile: str,
    cdp_port: int,
    target_url: str,
    blockers: list[dict[str, Any]] | None = None,
) -> str:
    """Create concise, actionable operator instructions tailored to the exact Blackbox Login blocker."""
    codes = {str(b.get("code") or "").lower() for b in (blockers or [])}
    if "needs_google_profile_signin" in codes:
        return (
            f"1. Profile Chrome `{chrome_profile}` chưa đăng nhập Google/Gmail cho luồng Google OAuth.\n"
            f"2. Chạy 1 lần duy nhất: `sf webqa gmail-setup --profile {chrome_profile}` (hoặc bấm 'Mở Chrome ({chrome_profile})' để đăng nhập Gmail).\n"
            f"3. Sau đó bấm '🤖 Tự đăng nhập Blackbox' để Mission tự hoàn tất OAuth & chạy 100% tự động."
        )
    if any("captcha" in c for c in codes):
        return (
            f"1. Hệ thống phát hiện cổng CAPTCHA/anti-bot và tuyệt đối KHÔNG tự bypass.\n"
            f"2. Bấm 'Mở Chrome ({chrome_profile})' (port CDP {cdp_port}), hoàn tất CAPTCHA / đăng nhập vào {target_url}.\n"
            f"3. Giữ nguyên cửa sổ Chrome mở rồi bấm '✅ Đã sẵn sàng — Chạy tự động'."
        )
    if "onboarding_paywall" in codes:
        return (
            f"1. Trang đích có màn thanh toán/thẻ tín dụng bắt buộc trong luồng onboarding (hệ thống tuyệt đối KHÔNG tự điền thông tin thanh toán).\n"
            f"2. Bấm 'Mở Chrome ({chrome_profile})' (port CDP {cdp_port}), chọn gói phù hợp trên {target_url} và giữ cửa sổ mở.\n"
            f"3. Sau khi vào được màn hình chính của app, bấm '✅ Đã sẵn sàng — Chạy tự động'."
        )
    if "onboarding_incomplete" in codes:
        return (
            f"1. Đã đăng nhập nhưng luồng khởi tạo (onboarding) trên {target_url} chưa tự vượt hết bước cuối.\n"
            f"2. Bấm '🤖 Tự đăng nhập Blackbox' để thử hoàn tất lại, hoặc bấm 'Mở Chrome ({chrome_profile})' (port CDP {cdp_port}) hoàn tất màn setup đến Dashboard chính.\n"
            f"3. Giữ cửa sổ Chrome mở rồi bấm '✅ Đã sẵn sàng — Chạy tự động' để REA quét đúng màn hình chính."
        )
    if "needs_totp_2fa" in codes or "totp_2fa_failed" in codes:
        return (
            f"1. Trang đích yêu cầu mã xác thực hai lớp (2FA / Authenticator app TOTP).\n"
            f"2. Lưu khóa Base32 hoặc `otpauth://totp/...` của tài khoản test vào vault `0600` qua: "
            f"`SF_WEBQA_TOTP_SECRET=<secret> sf webqa accounts set-totp {target_url} --email <email>` "
            f"(hoặc bấm 'Mở Chrome ({chrome_profile})' port CDP {cdp_port} để nhập mã thủ công).\n"
            f"3. Sau đó bấm '🤖 Tự đăng nhập Blackbox' (hoặc '✅ Đã sẵn sàng — Chạy tự động' nếu đã nhập tay)."
        )
    if "needs_email_verification" in codes or "needs_otp_or_verify" in codes:
        return (
            f"1. Trang đích yêu cầu xác minh email/OTP nhưng hộp thư Gmail tự động chưa sẵn sàng hoặc hết thời gian chờ.\n"
            f"2. Kiểm tra kết nối Gmail qua `sf webqa gmail-status --check-chrome` (hoặc đăng nhập thủ công trên Chrome `{chrome_profile}`).\n"
            f"3. Bấm '🤖 Tự đăng nhập Blackbox' để thử lại hoặc '✅ Đã sẵn sàng — Chạy tự động' sau khi đã xác minh."
        )
    return (
        f"1. Bấm '🤖 Tự đăng nhập Blackbox' để thử tự động đăng nhập lại (Email/Auto-Signup OTP/Google OAuth), hoặc\n"
        f"2. Bấm '🌐 Mở Chrome ({chrome_profile})' (port CDP {cdp_port}), đăng nhập vào {target_url} và giữ Chrome mở.\n"
        f"3. Bấm '✅ Đã sẵn sàng — Chạy tự động' để tổ chức AI tiếp quản."
    )


_REAL_SHOWCASE_FALLBACKS: tuple[dict[str, str], ...] = (
    {
        "website_url": "https://onlydict.com",
        "org_name": "OnlyDict",
        "industry": "Education & Language Learning",
        "social_url": "https://facebook.com/onlydict",
        "description": "OnlyDict là nền tảng học tiếng Anh và luyện thi IELTS trực tuyến với kho từ điển thông minh, tra từ tức thì khi đọc báo/xem video và hệ thống luyện đề tương tác.",
    },
    {
        "website_url": "https://trade.mexxai.com",
        "org_name": "MexxAI Trade",
        "industry": "FinTech & Market Analytics",
        "social_url": "https://facebook.com/mexxaitrade",
        "description": "MexxAI Trade là nền tảng phân tích biểu đồ thị trường tài chính thời gian thực với bộ chỉ báo kỹ thuật chuyên sâu, cảnh báo giá đa kênh và quản lý danh mục đầu tư.",
    },
)


def resolve_real_onboarding_profile(
    sf_root: Path,
    target_url: str,
    overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build a real-data onboarding profile from SoftwareFactory's deployed products & verified mail identity.

    Resolution priority (never self-crawls `target_url` and never falls back to `example.com`):
      1. Explicit per-mission `overrides` (`config.blackbox_onboarding_profile`)
      2. Optional operator profile file `<sf_root>/shared/credentials/onboarding-profile.json`
      3. Live deployed SoftwareFactory showcase websites (`onlydict.com`, `trade.mexxai.com`,
         plus any live HTTPS product URL registered in `dashboard/data/projects-registry.json`)
      4. Real configured Gmail address from `shared/credentials/web-qa-mail.json` / `tool-connectors-config.json`
    """
    root = Path(sf_root).resolve()
    target_host = (urllib.parse.urlparse(target_url).hostname or "").lower().removeprefix("www.")
    profile: dict[str, str] = {}

    # 1. Start with a real deployed SoftwareFactory product whose host != target_host
    candidates: list[dict[str, str]] = list(_REAL_SHOWCASE_FALLBACKS)
    reg_path = root / "dashboard" / "data" / "projects-registry.json"
    if reg_path.is_file():
        try:
            reg = json.loads(reg_path.read_text(encoding="utf-8"))
            items = reg.get("projects") if isinstance(reg, dict) else reg
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    blob = json.dumps(item, ensure_ascii=False)
                    for u in re.findall(r"https://[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", blob):
                        uh = (urllib.parse.urlparse(u).hostname or "").lower().removeprefix("www.")
                        if not uh or any(skip in uh for skip in ("localhost", "github.com", "npmjs.org", "w3.org", "example.com", "softwarefactory.mexxai.com")):
                            continue
                        if not any(c["website_url"].rstrip("/") == u.rstrip("/") for c in candidates):
                            candidates.append({
                                "website_url": u.rstrip("/"),
                                "org_name": str(item.get("name") or uh.split(".")[0].capitalize())[:80],
                                "industry": "Software & Digital Product",
                                "description": str(item.get("description") or f"Sản phẩm công nghệ trực tuyến tại {u}.")[:260],
                            })
        except Exception:
            pass

    chosen = next(
        (
            c for c in candidates
            if (urllib.parse.urlparse(c["website_url"]).hostname or "").lower().removeprefix("www.") != target_host
            and not target_host.endswith("." + (urllib.parse.urlparse(c["website_url"]).hostname or "").lower().removeprefix("www."))
        ),
        candidates[0],
    )
    profile.update({k: v for k, v in chosen.items() if v})

    # 2. Enrich with real configured Gmail identity (never fake @example.com)
    mail_cfg_p = root / "shared" / "credentials" / "web-qa-mail.json"
    if mail_cfg_p.is_file():
        try:
            mc = json.loads(mail_cfg_p.read_text(encoding="utf-8"))
            if isinstance(mc, dict) and str(mc.get("gmail_email") or "").strip():
                profile["email"] = str(mc["gmail_email"]).strip()
        except Exception:
            pass

    # 3. Overlay optional user-saved real business profile (`shared/credentials/onboarding-profile.json`)
    custom_p = root / "shared" / "credentials" / "onboarding-profile.json"
    if custom_p.is_file():
        try:
            cp_data = json.loads(custom_p.read_text(encoding="utf-8"))
            if isinstance(cp_data, dict):
                for k, v in cp_data.items():
                    if str(k).strip() and str(v or "").strip():
                        profile[str(k).strip()] = str(v).strip()[:260]
        except Exception:
            pass

    # 4. Overlay explicit per-mission overrides last
    if isinstance(overrides, dict):
        for k, v in overrides.items():
            if str(k).strip() and str(v or "").strip():
                profile[str(k).strip()] = str(v).strip()[:260]

    return profile


def run_mission_blackbox_login(
    *,
    target_url: str,
    sf_root: Path,
    chrome_profile: str = "",
    auth_provider: str = "auto",
    gmail_account: str | None = None,
    mail_source: str = "auto",
    email: str | None = None,
    password: str | None = None,
    totp_secret: str | None = None,
    totp_trust_device: bool = False,
    auto_register: bool = True,
    auto_onboarding: bool = True,
    onboarding_profile: dict[str, str] | None = None,
    require_auth: bool = True,
    signup_new: bool = False,
    force_login: bool = False,
    keep_open: bool = True,
    mail_timeout: float = 90.0,
    pacing_scale: float = 0.35,
    log_fn: Callable[[str], None] | None = None,
    driver_factory: Callable[..., Any] | None = None,
    mail_fetcher: Any = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Execute 100% URL-only Black-Box Auto-Login on Chrome CDP for a Long-Horizon Mission.

    Returns a fully redacted, structured result dict suitable for persisting inside
    `missions.preflight_json` and `missions.summary_json`.
    """
    root = Path(sf_root).resolve()
    t0 = time.monotonic()
    try:
        wqa = _import_web_qa(root)
    except Exception as exc:
        return {
            "ok": False,
            "authenticated": False,
            "auth_outcome": "error",
            "verdict": "FAIL",
            "chrome_profile": chrome_profile or "shared",
            "target_url": target_url,
            "origin": "",
            "account_email": "",
            "auth_method": "unknown",
            "reload_persisted": None,
            "live_tab_ready": False,
            "blocker_kind": "chrome_login",
            "blockers": [{"code": "web_qa_unavailable", "message": f"Blackbox Web QA library unavailable: {exc}"}],
            "discovered_routes": [],
            "blueprint": None,
            "report_md": "",
            "report_json": "",
            "duration_seconds": round(time.monotonic() - t0, 2),
            "error": str(exc)[:300],
        }

    provider = str(auth_provider or "auto").strip().lower()
    if provider not in _VALID_AUTH_PROVIDERS:
        provider = "auto"
    msrc = str(mail_source or "auto").strip().lower()
    if msrc not in _VALID_MAIL_SOURCES:
        msrc = "auto"

    prof_arg = (chrome_profile or "").strip() or None
    if prof_arg == "auto":
        prof_arg = None
    try:
        fallback_prof = str(wqa.resolve_default_qa_profile(root) or "shared")
    except Exception:
        fallback_prof = "shared"

    effective_onboarding_profile = resolve_real_onboarding_profile(
        root,
        target_url,
        onboarding_profile if isinstance(onboarding_profile, dict) else None,
    )

    try:
        cfg = wqa.FlowConfig(
            target_url=target_url,
            mode="ensure_auth",
            profile=prof_arg,
            fresh_context=False,
            keep_open=bool(keep_open),
            interactive=False,
            email=(email or "").strip() or None,
            password=(password or "").strip() or None,
            totp_secret=(totp_secret or "").strip() or None,
            totp_trust_device=bool(totp_trust_device),
            auth_provider=provider,
            gmail_account=(gmail_account or "").strip() or None,
            mail_source=msrc,
            mail_timeout=max(5.0, float(mail_timeout)),
            use_gmail_alias=True,
            auto_register=bool(auto_register),
            auto_onboarding=bool(auto_onboarding),
            onboarding_profile=effective_onboarding_profile,
            require_auth=bool(require_auth),
            signup_new=bool(signup_new),
            force_login=bool(force_login),
            out_dir=None,  # ALWAYS writes to <sf_root>/assessments/web-qa/... (never inside projects/)
            pacing_scale=max(0.0, float(pacing_scale)),
            sf_root=root,
        )
        flow = wqa.BlackBoxWebQAFlow(
            cfg,
            driver_factory=driver_factory,
            mail_fetcher=mail_fetcher,
            sleep_fn=sleep_fn,
            log_fn=log_fn,
        )
        report = flow.execute()
    except Exception as exc:
        mask_vals = ([password] if password else []) + list(wqa.redaction_variants(totp_secret))
        safe_err = wqa.redact_text(str(exc), mask_vals)[:300]
        return {
            "ok": False,
            "authenticated": False,
            "auth_outcome": "error",
            "verdict": "FAIL",
            "chrome_profile": prof_arg or fallback_prof,
            "target_url": target_url,
            "origin": "",
            "account_email": "",
            "auth_method": "unknown",
            "reload_persisted": None,
            "live_tab_ready": False,
            "blocker_kind": "chrome_login",
            "blockers": [{"code": "blackbox_runtime_error", "message": safe_err}],
            "discovered_routes": [],
            "blueprint": None,
            "report_md": "",
            "report_json": "",
            "duration_seconds": round(time.monotonic() - t0, 2),
            "error": safe_err,
        }

    summary = report.get("summary") or {}
    artifacts = report.get("artifacts") or {}
    blueprint = report.get("blueprint") if isinstance(report.get("blueprint"), dict) else None
    blockers = list(report.get("blockers") or [])
    verdict = str(report.get("verdict") or "FAIL")
    auth_outcome = str(summary.get("auth_outcome") or "unknown")
    authenticated = bool(summary.get("authenticated"))
    live_tab_ready = bool(summary.get("live_tab_ready"))
    auth_method = _infer_auth_method(report)

    ok = bool(
        (authenticated and not blockers)
        or (not require_auth and auth_outcome == "public_no_auth_needed" and verdict in ("PASS", "WARN") and not blockers)
        or (auth_outcome == "public_no_auth_needed" and verdict in ("PASS", "WARN") and not blockers)
    )

    discovered_routes: list[str] = []
    discovered_nav_items: list[dict[str, str]] = []
    if blueprint:
        for nav in (blueprint.get("nav_links") or [])[:30]:
            p = str((nav or {}).get("pathname") or "").strip()
            t = str((nav or {}).get("text") or "").strip()
            if p and p not in discovered_routes:
                discovered_routes.append(p)
            if p and t and p not in ("/terms", "/privacy", "/data-deletion"):
                discovered_nav_items.append({"pathname": p, "text": t[:80]})

    # Compact sanitized blueprint excerpt for Mission Control DB/UI
    compact_blueprint: dict[str, Any] | None = None
    if blueprint:
        compact_blueprint = {
            "landing_url": blueprint.get("landing_url") or "",
            "post_auth_url": blueprint.get("post_auth_url") or "",
            "landing_title": blueprint.get("landing_title") or "",
            "initial_auth_state": blueprint.get("initial_auth_state") or "unknown",
            "login_url": blueprint.get("login_url") or "",
            "login_field_roles": list(blueprint.get("login_field_roles") or []),
            "signup_url": blueprint.get("signup_url") or "",
            "signup_field_roles": list(blueprint.get("signup_field_roles") or []),
            "oauth_providers": list(blueprint.get("oauth_providers") or []),
            "captcha_providers": list(blueprint.get("captcha_providers") or []),
            "nav_links_count": len(blueprint.get("nav_links") or []),
        }

    blocker_kind = _infer_blocker_kind(blockers) if not ok else ""
    error_txt = ""
    if not ok:
        if blockers:
            error_txt = "; ".join(f"[{b.get('code')}] {b.get('message')}" for b in blockers[:2])[:300]
        else:
            fail_steps = [s for s in (report.get("steps") or []) if s.get("status") in ("fail", "blocked")]
            if fail_steps:
                error_txt = str(fail_steps[-1].get("detail") or f"Blackbox login verdict={verdict}")[:300]
            else:
                error_txt = f"Blackbox login did not authenticate (verdict={verdict}, outcome={auth_outcome})"

    final_live_url = str(
        summary.get("final_url")
        or (blueprint or {}).get("post_auth_url")
        or (blueprint or {}).get("landing_url")
        or report.get("target_url")
        or target_url
    )

    return {
        "ok": ok,
        "authenticated": authenticated,
        "auth_outcome": auth_outcome,
        "verdict": verdict,
        "chrome_profile": str(report.get("chrome_profile") or prof_arg or fallback_prof),
        "target_url": str(report.get("target_url") or target_url),
        "final_url": final_live_url,
        "startup_apis": mission_schema.startup(report.get("telemetry"), final_live_url) if ok else {},
        "origin": str(report.get("origin") or ""),
        "account_email": str(summary.get("account_email") or ""),
        "auth_method": auth_method,
        "onboarding_status": str(summary.get("onboarding_status") or "not_needed"),
        "onboarding_steps_completed": int(summary.get("onboarding_steps_completed") or 0),
        "reload_persisted": summary.get("reload_persisted"),
        "live_tab_ready": live_tab_ready,
        "blocker_kind": blocker_kind,
        "blockers": blockers,
        "discovered_routes": discovered_routes,
        "discovered_nav_items": discovered_nav_items[:30],
        "blueprint": compact_blueprint,
        "report_md": str(artifacts.get("report_md") or ""),
        "report_json": str(artifacts.get("report_json") or ""),
        "duration_seconds": float(report.get("duration_seconds") or round(time.monotonic() - t0, 2)),
        "error": error_txt,
    }
