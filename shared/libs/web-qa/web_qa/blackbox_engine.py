#!/usr/bin/env python3
"""
SoftwareFactory Black-Box Chrome Web QA Flow Engine
===================================================
End-to-end automated QA flow operating EXCLUSIVELY from a live website URL:
  1. `discover`  — Pure URL-only live DOM reconnaissance (auth state, login/signup
                   triggers & modals, form schemas, OAuth/CAPTCHA gates, nav surfaces)
  2. `signup`    — Automatic synthetic test account creation via live Chrome UI
                   (+ vault persistence with 0600 permissions & secret redaction)
  3. `login`     — Session reuse or automatic login + reload persistence verification
  4. `explore`   — Post-auth autonomous safe UI exploration & custom black-box scenarios
                   (strictly blocks destructive/financial/logout buttons during explore)
  5. `run_full`  — Full pipeline (`discover` -> `signup`/`login` -> `reload` -> `explore`
                   -> optional `logout & re-login roundtrip`) + JSON/Markdown/PNG evidence

HARD INVARIANTS:
  - ZERO project-code access: never imports, scans, or reads `<SF_ROOT>/projects/*`.
  - NEVER bypasses CAPTCHA / Turnstile / hCaptcha / reCAPTCHA / anti-bot gates
    (stops cleanly with `BLOCKED` or waits for manual completion in `--interactive` mode).
  - Follows SoftwareFactory centralized Chrome profiles, pacing jitter, and graceful close.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

from .account_vault import (
    AccountVault,
    BlackBoxBoundaryError,
    ensure_non_project_path,
    generate_synthetic_account,
    get_sf_root,
    redact_text,
    utc_now_iso,
    validate_target_url,
)
from .cdp_driver import ChromeTabDriver, resolve_default_qa_profile
from .google_oauth import execute_google_oauth_login
from .mail_verifier import GmailVerificationFetcher, VerificationArtifact
from .onboarding_handler import complete_onboarding_flow
from .reporting import prepare_run_dir, save_run_artifacts

_AUTH_COOKIE_RE = re.compile(
    r"(?:session|sess|token|auth|jwt|sid|next-auth|sb-|supabase|clerk|logged|user|refresh|access)",
    flags=re.IGNORECASE,
)
_AUTH_PATH_RE = re.compile(r"/(?:login|signin|sign-in|register|signup|sign-up|auth)(?:/|$)", flags=re.IGNORECASE)
_LOGIN_FALLBACK_PATHS = ("/login", "/signin", "/sign-in", "/auth/login", "/auth")
_SIGNUP_FALLBACK_PATHS = ("/register", "/signup", "/sign-up", "/auth/register", "/auth/signup")
_SUCCESS_TOAST_RE = re.compile(
    r"\b(account\s+created|successfully\s+registered|welcome|signed\s+up|registration\s+successful|login\s+successful)\b"
    r"|đăng\s*k[ýí]\s*thành\s*công|tạo\s*tài\s*khoản\s*thành\s*công|chào\s*mừng",
    flags=re.IGNORECASE,
)
_ERROR_ALERT_RE = re.compile(
    r"\b(invalid|incorrect|failed|error|already\s+exists|already\s+registered|taken|required|too\s+short|too\s+weak|unauthorized|forbidden|expired|rate\s+limit|too\s+many)\b"
    r"|không\s*hợp\s*lệ|sai\s*(mật\s*khẩu|email|tài\s*khoản)|đã\s*tồn\s*tại|thất\s*bại|lỗi|bắt\s*buộc|vui\s*lòng\s*thử\s*lại|k[íý]\s*tự\s*đặc\s*biệt|không\s*khớp",
    flags=re.IGNORECASE,
)
_ALREADY_EXISTS_RE = re.compile(
    r"\b(already\s+(exists|registered|in\s+use|taken)|duplicate\s+email|account\s+exists)\b|đã\s*(tồn\s*tại|được\s*đăng\s*k[ýí])",
    flags=re.IGNORECASE,
)


@dataclass
class FlowConfig:
    target_url: str
    mode: str = "full"  # discover | signup | login | explore | ensure_auth | full
    profile: str | None = None
    fresh_context: bool = False
    keep_open: bool = False
    interactive: bool = False
    interactive_timeout: float = 180.0
    email: str | None = None
    password: str | None = None
    username: str | None = None
    display_name: str | None = None
    email_base: str | None = None
    email_domain: str = "example.com"
    auth_provider: str = "auto"  # auto | email | google
    gmail_account: str | None = None
    mail_source: str = "auto"  # auto | gmail-cli | imap | chrome-gmail | none
    mail_timeout: float = 90.0
    use_gmail_alias: bool = True
    auto_register: bool = True
    require_auth: bool = True
    auto_onboarding: bool = True
    onboarding_max_steps: int = 16
    onboarding_profile: dict[str, str] | None = None
    signup_new: bool = False
    force_login: bool = False
    verify_roundtrip: bool = False
    max_pages: int = 6
    max_actions_per_page: int = 3
    search_query: str | None = None
    scenario_path: str | None = None
    out_dir: str | None = None
    viewport: tuple[int, int] | None = None
    pacing_scale: float = 0.45  # Responsive human-like pacing for interactive QA
    sf_root: Path | None = None
    vault_path: Path | None = None


@dataclass
class StepRecord:
    phase: str
    action: str
    status: str  # ok | warn | fail | blocked | skipped
    detail: str
    url: str = ""
    ts: str = field(default_factory=utc_now_iso)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = {
            "ts": self.ts,
            "phase": self.phase,
            "action": self.action,
            "status": self.status,
            "detail": self.detail,
            "url": self.url,
        }
        if self.extra:
            d["extra"] = self.extra
        return d


class BlackBoxWebQAFlow:
    """Orchestrates pure URL-driven Chrome QA: discover, signup, login, reload, explore & roundtrip."""

    def __init__(
        self,
        config: FlowConfig,
        *,
        driver_factory: Callable[..., Any] | None = None,
        mail_fetcher: Any = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        log_fn: Callable[[str], None] | None = None,
    ):
        self.sf_root = get_sf_root(config.sf_root)
        self.normalized_url, self.origin, self.site_slug = validate_target_url(config.target_url)
        self.config = config
        if config.scenario_path:
            ensure_non_project_path(config.scenario_path, self.sf_root)
        if config.out_dir:
            ensure_non_project_path(config.out_dir, self.sf_root)

        self.profile = resolve_default_qa_profile(self.sf_root, config.profile)
        self.vault = AccountVault(config.vault_path, sf_root=self.sf_root)
        self._driver_factory = driver_factory or ChromeTabDriver
        self._sleep = sleep_fn
        self._log_fn = log_fn
        self.mail_fetcher = mail_fetcher or GmailVerificationFetcher(
            mail_source=config.mail_source,
            gmail_account=config.gmail_account,
            sf_root=self.sf_root,
            sleep_fn=sleep_fn,
            log_fn=self._log,
        )
        self._secrets_to_redact: list[str] = []
        if config.password:
            self._secrets_to_redact.append(config.password)

        self.run_id, self.run_dir, self.shots_dir = prepare_run_dir(
            self.site_slug,
            config.mode,
            out_dir=config.out_dir,
            sf_root=self.sf_root,
        )
        self.steps: list[StepRecord] = []
        self.screenshots: list[dict[str, str]] = []
        self.blockers: list[dict[str, str]] = []
        self._shot_counter = 0

    def _log(self, msg: str) -> None:
        if self._log_fn:
            self._log_fn(redact_text(msg, self._secrets_to_redact))

    def _record_step(
        self,
        phase: str,
        action: str,
        status: str,
        detail: str,
        *,
        url: str = "",
        extra: dict[str, Any] | None = None,
    ) -> None:
        safe_detail = redact_text(detail, self._secrets_to_redact)
        self.steps.append(
            StepRecord(
                phase=phase,
                action=action,
                status=status,
                detail=safe_detail,
                url=url,
                extra=extra or {},
            )
        )
        self._log(f"[{phase}] {action}: {status.upper()} — {safe_detail}")

    def _add_blocker(self, code: str, message: str) -> None:
        safe_msg = redact_text(message, self._secrets_to_redact)
        if not any(b.get("code") == code and b.get("message") == safe_msg for b in self.blockers):
            self.blockers.append({"code": code, "message": safe_msg})

    def _capture_shot(self, driver: Any, label: str) -> str | None:
        self._shot_counter += 1
        safe_lbl = re.sub(r"[^a-z0-9_-]+", "-", label.lower()).strip("-") or "shot"
        filename = f"{self._shot_counter:02d}_{safe_lbl}.png"
        full_path = self.shots_dir / filename
        try:
            driver.screenshot(full_path)
            rel = f"screenshots/{filename}"
            self.screenshots.append({"label": label, "rel_path": rel, "path": str(full_path)})
            return rel
        except Exception as exc:
            self._log(f"Screenshot skipped ({label}): {exc}")
            return None

    def _pace(self, seconds: float = 0.6) -> None:
        dur = max(0.0, float(seconds) * max(0.0, float(self.config.pacing_scale)))
        if dur > 0:
            self._sleep(dur)

    def _inspect(self, driver: Any) -> dict[str, Any]:
        """Inspect live DOM and enrich auth state with cookie names (NEVER values)."""
        snap = driver.inspect_page()
        cookie_names: list[str] = []
        try:
            cookie_names = driver.get_cookie_names()
        except Exception:
            cookie_names = []
        auth_cookies = [c for c in cookie_names if _AUTH_COOKIE_RE.search(c)]
        snap["cookie_names_count"] = len(cookie_names)
        snap["auth_cookie_names"] = auth_cookies[:15]

        auth = snap.get("auth_state") or {}
        state = str(auth.get("state") or "unknown")
        triggers = snap.get("triggers") or {}
        forms = snap.get("forms") or []
        visible_auth_forms = [f for f in forms if f.get("form_kind") in ("login", "signup")]

        if auth_cookies:
            signals = list(auth.get("authenticated_signals") or [])
            signals.append(f"auth_cookies:{','.join(auth_cookies[:4])}")
            auth["authenticated_signals"] = signals
            if (
                (state == "unknown" or (state == "unauthenticated" and float(auth.get("confidence") or 0.0) <= 0.75))
                and not visible_auth_forms
                and not triggers.get("login")
                and not _AUTH_PATH_RE.search(str(snap.get("pathname") or ""))
            ):
                auth["state"] = "authenticated"
                auth["confidence"] = max(float(auth.get("confidence") or 0.0), 0.78)
        snap["auth_state"] = auth
        return snap

    @staticmethod
    def _find_form(snap: dict[str, Any], target_kind: str) -> dict[str, Any] | None:
        forms = snap.get("forms") or []
        # Exact match first (modal forms are already sorted first by inspector)
        for f in forms:
            if f.get("form_kind") == target_kind:
                return f
        # Accept password+identifier form if target is login or signup and nothing stricter matched
        if target_kind == "login":
            for f in forms:
                roles = set(f.get("field_roles") or [])
                if "password" in roles and ("email" in roles or "username" in roles or "other" in roles):
                    return f
                if (
                    "email" in roles
                    and "phone" not in roles
                    and len(f.get("fields") or []) <= 2
                    and f.get("form_kind") not in ("search", "other")
                ):
                    return f
        if target_kind == "signup":
            for f in forms:
                roles = set(f.get("field_roles") or [])
                if "confirm_password" in roles or ("password" in roles and ("display_name" in roles or "terms_checkbox" in roles)):
                    return f
        return None

    def _wait_interactive_gate(
        self,
        driver: Any,
        *,
        gate_name: str,
        prompt: str,
        resolved_predicate: Callable[[dict[str, Any]], bool],
    ) -> tuple[bool, dict[str, Any]]:
        """Pause in `--interactive` mode so a human can complete CAPTCHA / OTP / OAuth directly in Chrome."""
        snap = self._inspect(driver)
        if not self.config.interactive:
            return False, snap
        self._log(
            f"[INTERACTIVE GATE: {gate_name}] {prompt} "
            f"(Waiting up to {int(self.config.interactive_timeout)}s in Chrome...)"
        )
        deadline = time.monotonic() + max(5.0, float(self.config.interactive_timeout))
        while time.monotonic() < deadline:
            self._sleep(2.0)
            try:
                snap = self._inspect(driver)
            except Exception:
                continue
            if resolved_predicate(snap):
                return True, snap
        return False, snap

    def _open_auth_surface(
        self,
        driver: Any,
        target_kind: str,
        *,
        allow_fallback_paths: bool = True,
    ) -> tuple[dict[str, Any] | None, dict[str, Any], str]:
        """
        Navigate or open modal/tab to reveal the requested auth form (`login` or `signup`)
        strictly using live webpage triggers & URLs — ZERO project-code assumptions.

        Returns:
            (matched_form_or_None, latest_snapshot, entry_method)
        """
        snap = self._inspect(driver)
        form = self._find_form(snap, target_kind)
        if form:
            return form, snap, "already_visible"

        # Step A: If an opposite auth form is open, try its in-form / modal mode-switch triggers first
        for f in snap.get("forms") or []:
            for sw in f.get("mode_switch_triggers") or []:
                if sw.get("target_mode") == target_kind or (
                    target_kind == "signup" and re.search(r"sign\s*up|register|create|đăng\s*k|tạo", sw.get("text", ""), re.I)
                ) or (
                    target_kind == "login" and re.search(r"sign\s*in|log\s*in|đăng\s*nhập", sw.get("text", ""), re.I)
                ):
                    res = driver.click_selector(sw["selector"])
                    if res.get("ok"):
                        self._pace(0.8)
                        driver.wait_settled(idle_ms=700, max_wait=5.0)
                        snap = self._inspect(driver)
                        found = self._find_form(snap, target_kind)
                        if found:
                            return found, snap, f"mode_switch:{sw.get('text', '')}"

        # Step B: Click best discovered trigger on current page (e.g. navbar "Sign Up" / "Login" button)
        triggers = (snap.get("triggers") or {}).get(target_kind) or []
        for trig in triggers[:3]:
            before_url = snap.get("url", "")
            res = driver.click_selector(trig["selector"])
            if not res.get("ok") and trig.get("href"):
                driver.goto(urljoin(self.origin, trig["href"]))
            else:
                self._pace(0.9)
                driver.wait_settled(idle_ms=800, max_wait=6.0)
            snap = self._inspect(driver)
            found = self._find_form(snap, target_kind)
            if found:
                return found, snap, f"trigger:{trig.get('text') or trig.get('href')}"
            gates = snap.get("gates") or {}
            if gates.get("captcha_detected") or gates.get("oauth_only_detected"):
                return None, snap, f"gate_after_trigger:{trig.get('text') or trig.get('href')}"
            # If href link didn't navigate via click, follow href explicitly
            if trig.get("href") and snap.get("url", "") == before_url and not snap.get("has_open_modal"):
                driver.goto(urljoin(self.origin, trig["href"]))
                snap = self._inspect(driver)
                found = self._find_form(snap, target_kind)
                if found:
                    return found, snap, f"href:{trig.get('href')}"
            # Even if a different auth form opened (e.g., modal defaults to login), check mode switch inside it!
            for f in snap.get("forms") or []:
                for sw in f.get("mode_switch_triggers") or []:
                    if sw.get("target_mode") == target_kind:
                        driver.click_selector(sw["selector"])
                        self._pace(0.8)
                        driver.wait_settled(idle_ms=700, max_wait=5.0)
                        snap = self._inspect(driver)
                        found = self._find_form(snap, target_kind)
                        if found:
                            return found, snap, f"trigger_then_switch:{sw.get('text', '')}"

        # Step C: 2-hop discovery for signup — many apps put only "Sign In" in header and "Sign Up" inside Login modal/page!
        if target_kind == "signup":
            login_trigs = (snap.get("triggers") or {}).get("login") or []
            if login_trigs:
                trig = login_trigs[0]
                driver.click_selector(trig["selector"])
                self._pace(0.9)
                driver.wait_settled(idle_ms=800, max_wait=6.0)
                snap = self._inspect(driver)
                gates = snap.get("gates") or {}
                if gates.get("captcha_detected") or gates.get("oauth_only_detected"):
                    return None, snap, f"gate_via_login:{trig.get('text') or trig.get('href')}"
                # Check signup triggers or mode switches now visible inside the login page/modal
                for f in snap.get("forms") or []:
                    for sw in f.get("mode_switch_triggers") or []:
                        if sw.get("target_mode") == "signup":
                            driver.click_selector(sw["selector"])
                            self._pace(0.8)
                            driver.wait_settled(idle_ms=700, max_wait=5.0)
                            snap = self._inspect(driver)
                            found = self._find_form(snap, "signup")
                            if found:
                                return found, snap, f"via_login_switch:{sw.get('text', '')}"
                for strig in ((snap.get("triggers") or {}).get("signup") or [])[:2]:
                    driver.click_selector(strig["selector"])
                    self._pace(0.8)
                    driver.wait_settled(idle_ms=700, max_wait=5.0)
                    snap = self._inspect(driver)
                    found = self._find_form(snap, "signup")
                    if found:
                        return found, snap, f"via_login_trigger:{strig.get('text', '')}"

        # Step D: Last-resort live browser convention probe (ONLY if landing had no clickable form/trigger)
        if allow_fallback_paths:
            fallback_paths = _SIGNUP_FALLBACK_PATHS if target_kind == "signup" else _LOGIN_FALLBACK_PATHS
            for path in fallback_paths:
                probe_url = urljoin(self.origin, path)
                try:
                    driver.goto(probe_url, settle_ms=700)
                except Exception:
                    continue
                snap = self._inspect(driver)
                if (snap.get("error_overlay") or {}).get("detected"):
                    continue
                found = self._find_form(snap, target_kind)
                if found:
                    return found, snap, f"fallback_route:{path}"
                # Check if auth route opened login and has a signup switch
                if target_kind == "signup":
                    for f in snap.get("forms") or []:
                        for sw in f.get("mode_switch_triggers") or []:
                            if sw.get("target_mode") == "signup":
                                driver.click_selector(sw["selector"])
                                self._pace(0.7)
                                driver.wait_settled(idle_ms=600, max_wait=4.0)
                                snap = self._inspect(driver)
                                found = self._find_form(snap, "signup")
                                if found:
                                    return found, snap, f"fallback_route_switch:{path}"

        return None, snap, "not_found"

    def _discover_phase(self, driver: Any) -> dict[str, Any]:
        """Stage 1: Pure URL-only live website reconnaissance."""
        driver.goto(self.normalized_url)
        landing = self._inspect(driver)
        self._capture_shot(driver, "landing")

        auth_state = (landing.get("auth_state") or {}).get("state", "unknown")
        self._record_step(
            "discover",
            "open_landing",
            "warn" if (landing.get("error_overlay") or {}).get("detected") else "ok",
            f"Loaded {landing.get('url')} | title={landing.get('title')!r} | auth_state={auth_state}",
            url=str(landing.get("url") or self.normalized_url),
        )

        blueprint: dict[str, Any] = {
            "discovered_at": utc_now_iso(),
            "source_mode": "live_url_only_blackbox",
            "target_url": self.normalized_url,
            "origin": self.origin,
            "site_slug": self.site_slug,
            "landing_url": landing.get("url"),
            "landing_title": landing.get("title"),
            "lang": landing.get("lang"),
            "initial_auth_state": auth_state,
            "initial_auth_signals": landing.get("auth_state"),
            "landing_headings": landing.get("headings") or [],
            "landing_error_overlay": landing.get("error_overlay"),
            "login_url": "",
            "login_entry_method": "",
            "login_field_roles": [],
            "login_form_in_modal": False,
            "signup_url": "",
            "signup_entry_method": "",
            "signup_field_roles": [],
            "signup_form_in_modal": False,
            "oauth_providers": sorted({t.get("provider", "oauth") for t in ((landing.get("triggers") or {}).get("oauth") or [])}),
            "captcha_providers": list((landing.get("gates") or {}).get("captcha_providers") or []),
            "nav_links": [
                {"url": n.get("url"), "pathname": n.get("pathname"), "text": n.get("text")}
                for n in ((landing.get("explore_targets") or {}).get("nav_links") or [])[:20]
            ],
            "tabs_count": len((landing.get("explore_targets") or {}).get("tabs") or []),
            "search_inputs_count": len((landing.get("explore_targets") or {}).get("search_inputs") or []),
        }

        if (landing.get("gates") or {}).get("captcha_detected"):
            provs = ", ".join((landing.get("gates") or {}).get("captcha_providers") or [])
            self._add_blocker("captcha_on_landing", f"Anti-bot/CAPTCHA detected on landing page ({provs}); will never bypass.")
            self._record_step("discover", "captcha_check", "blocked", f"Detected {provs}", url=str(landing.get("url") or ""))
            return blueprint

        # Probe login & signup surfaces ONLY if not already authenticated
        if auth_state != "authenticated":
            login_form, login_snap, login_method = self._open_auth_surface(driver, "login")
            oauth_seen = set(blueprint["oauth_providers"])
            for t in ((login_snap.get("triggers") or {}).get("oauth") or []):
                oauth_seen.add(t.get("provider", "oauth"))
            captcha_seen = set(blueprint["captcha_providers"])
            captcha_seen.update((login_snap.get("gates") or {}).get("captcha_providers") or [])

            if login_form:
                blueprint["login_url"] = login_snap.get("url", "")
                blueprint["login_entry_method"] = login_method
                blueprint["login_field_roles"] = list(login_form.get("field_roles") or [])
                blueprint["login_form_in_modal"] = bool(login_form.get("in_modal"))
                self._capture_shot(driver, "discover_login")
                self._record_step(
                    "discover",
                    "probe_login_surface",
                    "ok",
                    f"Found login form via {login_method} | fields={blueprint['login_field_roles']}",
                    url=str(login_snap.get("url") or ""),
                )
            else:
                self._record_step(
                    "discover",
                    "probe_login_surface",
                    "ok" if oauth_seen else "warn",
                    f"Found OAuth login surface (oauth={sorted(oauth_seen)})"
                    if oauth_seen
                    else "No email/password or OAuth login surface found",
                    url=str(login_snap.get("url") or ""),
                )

            # Now probe signup surface (from current page/modal first, else back to landing)
            signup_form, signup_snap, signup_method = self._open_auth_surface(driver, "signup", allow_fallback_paths=False)
            if not signup_form:
                driver.goto(self.normalized_url)
                signup_form, signup_snap, signup_method = self._open_auth_surface(driver, "signup", allow_fallback_paths=True)

            for t in ((signup_snap.get("triggers") or {}).get("oauth") or []):
                oauth_seen.add(t.get("provider", "oauth"))
            captcha_seen.update((signup_snap.get("gates") or {}).get("captcha_providers") or [])

            if signup_form:
                blueprint["signup_url"] = signup_snap.get("url", "")
                blueprint["signup_entry_method"] = signup_method
                blueprint["signup_field_roles"] = list(signup_form.get("field_roles") or [])
                blueprint["signup_form_in_modal"] = bool(signup_form.get("in_modal"))
                self._capture_shot(driver, "discover_signup")
                self._record_step(
                    "discover",
                    "probe_signup_surface",
                    "ok",
                    f"Found signup form via {signup_method} | fields={blueprint['signup_field_roles']}",
                    url=str(signup_snap.get("url") or ""),
                )
            else:
                self._record_step(
                    "discover",
                    "probe_signup_surface",
                    "ok" if oauth_seen else "warn",
                    f"Found OAuth signup surface (oauth={sorted(oauth_seen)})"
                    if oauth_seen
                    else "No signup form discovered",
                    url=str(signup_snap.get("url") or ""),
                )

            blueprint["oauth_providers"] = sorted(oauth_seen)
            blueprint["captcha_providers"] = sorted(captcha_seen)
            # Return cleanly to target URL after discovery probes
            driver.goto(self.normalized_url)
        else:
            self._record_step(
                "discover",
                "auth_surface_probe",
                "skipped",
                "Profile is already authenticated on this origin; skipping unauthenticated auth-form probes.",
                url=str(landing.get("url") or ""),
            )

        return blueprint

    def _fill_form_fields(
        self,
        driver: Any,
        form: dict[str, Any],
        account: dict[str, Any],
        *,
        is_signup: bool,
    ) -> list[str]:
        """Dynamically fill every semantic field in a discovered form."""
        filled_roles: list[str] = []
        fields = form.get("fields") or []
        has_explicit_identifier = any(f.get("role") in ("email", "username") for f in fields)
        fallback_identifier_used = False

        for fld in fields:
            if fld.get("disabled"):
                continue
            role = str(fld.get("role") or "other")
            sel = str(fld.get("selector") or "")
            if not sel:
                continue

            if role == "terms_checkbox" and is_signup:
                res = driver.set_checkbox(sel, True)
                if res.get("ok"):
                    filled_roles.append("terms_checkbox")
                continue
            if role in ("remember_checkbox", "checkbox", "search", "otp_code"):
                continue

            val: str | None = None
            if role == "email":
                val = str(account.get("email") or "")
            elif role == "username":
                val = str(account.get("username") or account.get("email") or "")
            elif role == "display_name":
                val = str(account.get("display_name") or "SF QA Tester")
            elif role == "first_name":
                val = str(account.get("first_name") or "SFQA")
            elif role == "last_name":
                val = str(account.get("last_name") or "Tester")
            elif role == "phone":
                val = "+15550109999"
            elif role == "password":
                val = str(account.get("password") or "")
            elif role == "confirm_password":
                val = str(account.get("password") or "")
            elif role == "other" and not has_explicit_identifier and not fallback_identifier_used:
                # Login/signup forms sometimes use generic <input type="text"> without email placeholder
                if fld.get("input_type") in ("text", ""):
                    val = str(account.get("email") or account.get("username") or "")
                    fallback_identifier_used = True

            if val is not None:
                res = driver.fill_selector(sel, val)
                if res.get("ok"):
                    filled_roles.append(role)
                    self._pace(0.35)
        return filled_roles

    def _submit_form(self, driver: Any, form: dict[str, Any]) -> str:
        """Click the discovered submit button (or press Enter as fallback)."""
        btn = form.get("submit_button")
        if btn and btn.get("selector") and not btn.get("disabled"):
            res = driver.click_selector(btn["selector"])
            if res.get("ok"):
                return f"clicked_submit:{btn.get('text', '')}"
        driver.press_key("Enter")
        return "pressed_enter"

    def _check_post_submit_outcome(
        self,
        driver: Any,
        *,
        before_url: str,
        before_cookies: set[str],
        net_mark: dict[str, int],
        phase: str,
    ) -> tuple[str, dict[str, Any], str]:
        """
        Evaluate whether signup or login succeeded, hit a gate, or failed.
        Returns (outcome_code, snapshot, detail).
        """
        self._pace(1.1)
        driver.wait_settled(idle_ms=1000, max_wait=8.0)
        snap = self._inspect(driver)
        delta = driver.telemetry.delta_since(net_mark)
        api_resps = delta.get("api_responses") or []
        post_resps = [r for r in api_resps if r.get("method") in ("POST", "PUT", "PATCH")]

        gates = snap.get("gates") or {}
        if gates.get("captcha_detected") and not gates.get("captcha_solved"):
            provs = ", ".join(gates.get("captcha_providers") or [])
            return "blocked_captcha", snap, f"CAPTCHA/anti-bot gate appeared ({provs})"

        if gates.get("email_verification_detected") or self._find_form(snap, "otp"):
            hints = "; ".join((gates.get("email_verification_hints") or [])[:2])
            return "needs_email_verification", snap, hints or "Email verification / OTP required"

        alerts = snap.get("alerts") or []
        error_alerts = [a for a in alerts if _ERROR_ALERT_RE.search(a)]
        already_exists = any(_ALREADY_EXISTS_RE.search(a) for a in alerts)
        success_toasts = [a for a in alerts if _SUCCESS_TOAST_RE.search(a)]

        # Check explicit HTTP 4xx/5xx on auth POST requests
        failed_posts = [r for r in post_resps if int(r.get("status") or 0) >= 400]
        succeeded_posts = [r for r in post_resps if 200 <= int(r.get("status") or 0) < 300]

        if already_exists or any(int(r.get("status") or 0) == 409 for r in failed_posts):
            msg = "; ".join(error_alerts[:2]) or "HTTP 409 account already exists"
            return "already_exists", snap, msg

        if failed_posts and (snap.get("auth_state") or {}).get("state") != "authenticated":
            first = failed_posts[0]
            msg = f"HTTP {first.get('status')} on {first.get('method')} {first.get('url')}"
            if error_alerts:
                msg += f" | alerts={error_alerts[:2]}"
            return "failed", snap, msg

        if error_alerts and not success_toasts and (snap.get("auth_state") or {}).get("state") != "authenticated":
            return "failed", snap, f"Form error: {'; '.join(error_alerts[:2])}"

        after_state = (snap.get("auth_state") or {}).get("state", "unknown")
        after_cookies = set(snap.get("auth_cookie_names") or [])
        new_auth_cookies = sorted(after_cookies - before_cookies)
        visible_auth_forms = [f for f in (snap.get("forms") or []) if f.get("form_kind") in ("login", "signup")]

        if after_state == "authenticated":
            return "authenticated", snap, f"Authenticated at {snap.get('url')} (new_auth_cookies={new_auth_cookies})"

        # If signup succeeded and redirected to a login form (common pattern)
        if phase == "signup" and (
            (succeeded_posts and self._find_form(snap, "login"))
            or (success_toasts and self._find_form(snap, "login"))
        ):
            return "created_needs_login", snap, f"Account created; redirected to login ({snap.get('url')})"

        # SPA heuristic: modal closed or URL left auth page + no error alerts + (2xx POST or new auth cookie)
        left_auth_route = (
            _AUTH_PATH_RE.search(urlparse(before_url).path or "") is not None
            and _AUTH_PATH_RE.search(str(snap.get("pathname") or "")) is None
        )
        if not visible_auth_forms and not error_alerts and (succeeded_posts or new_auth_cookies or left_auth_route):
            return "authenticated", snap, f"Auth form cleared and navigated to {snap.get('url')}"

        if phase == "signup" and (succeeded_posts or success_toasts):
            return "created_needs_login", snap, f"Signup API succeeded ({len(succeeded_posts)} 2xx POSTs); verifying via login"

        return "uncertain", snap, f"Post-submit state unclear at {snap.get('url')} (auth_state={after_state})"

    def _try_logout(self, driver: Any, *, phase: str) -> bool:
        """Attempt to click a visible logout trigger (directly or via account dropdown menu)."""
        snap = self._inspect(driver)
        logout_trigs = (snap.get("triggers") or {}).get("logout") or []
        if not logout_trigs:
            for menu in ((snap.get("triggers") or {}).get("account_menu") or [])[:2]:
                driver.click_selector(menu["selector"])
                self._pace(0.6)
                snap = self._inspect(driver)
                logout_trigs = (snap.get("triggers") or {}).get("logout") or []
                if logout_trigs:
                    break
        if not logout_trigs:
            return False
        driver.click_selector(logout_trigs[0]["selector"])
        self._pace(1.0)
        driver.wait_settled(idle_ms=900, max_wait=6.0)
        after = self._inspect(driver)
        logged_out = (after.get("auth_state") or {}).get("state") != "authenticated"
        self._record_step(
            phase,
            "logout",
            "ok" if logged_out else "warn",
            f"Clicked logout ({logout_trigs[0].get('text')!r}) -> auth_state={(after.get('auth_state') or {}).get('state')}",
            url=str(after.get("url") or ""),
        )
        return logged_out

    def _find_google_oauth_trigger(self, snap: dict[str, Any]) -> dict[str, Any] | None:
        oauth_trigs = (snap.get("triggers") or {}).get("oauth") or []
        google_trigs = [t for t in oauth_trigs if str(t.get("provider") or "").lower() == "google"]
        if not google_trigs:
            return None
        # Prefer explicit <a href="..."> OAuth links over nested <button> elements
        for t in google_trigs:
            if t.get("href"):
                return t
        return google_trigs[0]

    def _fill_otp_and_submit(
        self,
        driver: Any,
        snap: dict[str, Any],
        otp_code: str,
        *,
        phase: str,
    ) -> tuple[str, dict[str, Any], str]:
        """Fill single or split-box OTP inputs and verify post-submit auth transition."""
        before_url = str(snap.get("url") or "")
        before_cookies = set(snap.get("auth_cookie_names") or [])
        otp_form = self._find_form(snap, "otp")
        net_mark = driver.telemetry.marker()

        filled_ok = False
        if otp_form:
            fields = otp_form.get("fields") or []
            if otp_form.get("is_split_otp"):
                digit_fields = sorted(
                    [f for f in fields if f.get("role") == "otp_digit" and not f.get("disabled")],
                    key=lambda f: int(f.get("otp_index", 0)),
                )
                for idx, fld in enumerate(digit_fields):
                    if idx < len(otp_code) and fld.get("selector"):
                        res = driver.fill_selector(fld["selector"], otp_code[idx])
                        if res.get("ok"):
                            filled_ok = True
                        self._pace(0.15)
            else:
                target_field = next(
                    (f for f in fields if f.get("role") == "otp_code" and not f.get("disabled")),
                    None,
                )
                if target_field is None:
                    target_field = next(
                        (f for f in fields if f.get("input_type") in ("text", "tel", "number", "") and not f.get("disabled")),
                        None,
                    )
                if target_field and target_field.get("selector"):
                    res = driver.fill_selector(target_field["selector"], otp_code)
                    filled_ok = bool(res.get("ok"))
        else:
            # Generic fallback if a verification page has one visible non-password text/tel input
            for form in snap.get("forms") or []:
                for fld in form.get("fields") or []:
                    if fld.get("input_type") in ("text", "tel", "number", "") and not fld.get("disabled") and fld.get("selector"):
                        res = driver.fill_selector(fld["selector"], otp_code)
                        if res.get("ok"):
                            filled_ok = True
                            otp_form = form
                            break
                if filled_ok:
                    break

        if not filled_ok:
            return "otp_input_not_found", snap, "Could not locate OTP input field on verification page"

        self._capture_shot(driver, f"{phase}_otp_filled")
        self._record_step(
            phase,
            "fill_otp_from_mail",
            "ok",
            f"Filled {len(otp_code)}-char verification code fetched from Gmail",
            url=before_url,
        )

        # Wait briefly in case split-OTP auto-submits on the final digit
        self._pace(1.0)
        driver.wait_settled(idle_ms=700, max_wait=4.0)
        mid_snap = self._inspect(driver)
        if (mid_snap.get("auth_state") or {}).get("state") == "authenticated":
            return "authenticated", mid_snap, f"OTP auto-submitted and authenticated at {mid_snap.get('url')}"

        if otp_form:
            self._submit_form(driver, otp_form)
        else:
            driver.press_key("Enter")

        return self._check_post_submit_outcome(
            driver,
            before_url=before_url,
            before_cookies=before_cookies,
            net_mark=net_mark,
            phase=phase,
        )

    def _complete_email_verification(
        self,
        driver: Any,
        *,
        account: dict[str, Any],
        snap: dict[str, Any],
        started_epoch: float,
        phase: str,
    ) -> tuple[str, dict[str, Any], str]:
        """Automatically poll Gmail for OTP code or verification link and complete verification in Chrome."""
        if (self.config.mail_source or "").lower() == "none":
            return "disabled", snap, "Automatic mail fetching disabled (--mail-source none)."

        recipient = str(account.get("email") or "").strip()
        if not recipient or "@" not in recipient:
            return "no_recipient", snap, "No valid recipient email available for mail polling."

        site_host = (urlparse(self.origin).hostname or "").lower()
        self._record_step(
            phase,
            "poll_mail_verification",
            "ok",
            f"Polling Gmail ({self.config.mail_source}) for OTP/verification link to {recipient}",
            url=str(snap.get("url") or ""),
        )
        art: VerificationArtifact = self.mail_fetcher.wait_for_verification_email(
            recipient_email=recipient,
            site_host=site_host,
            since_epoch=started_epoch,
            timeout=self.config.mail_timeout,
            driver=driver,
        )
        if not art.found:
            return "mail_timeout", snap, art.error or f"No verification email arrived for {recipient}"

        if art.otp_code:
            self._secrets_to_redact.append(art.otp_code)
        self._record_step(
            phase,
            "received_mail_verification",
            "ok",
            f"Fetched via {art.source} | subject={art.subject[:80]!r} | has_otp={bool(art.otp_code)} | has_link={bool(art.verify_url)}",
            url=str(snap.get("url") or ""),
            extra=art.to_safe_dict(),
        )

        # Priority 1: If OTP code arrived AND page has an OTP input (or no verify_url)
        if art.otp_code and (self._find_form(snap, "otp") or not art.verify_url):
            otp_outcome, post_snap, detail = self._fill_otp_and_submit(driver, snap, art.otp_code, phase=phase)
            self._capture_shot(driver, f"{phase}_after_otp_{otp_outcome}")
            if otp_outcome in ("authenticated", "created_needs_login"):
                return otp_outcome, post_snap, detail
            # If OTP attempt failed but email ALSO included a magic/verification link, fall through to link!
            if not art.verify_url:
                return otp_outcome, post_snap, detail
            snap = post_snap

        # Priority 2: Open verification / activation / magic link directly in Chrome
        if art.verify_url:
            before_cookies = set(snap.get("auth_cookie_names") or [])
            driver.goto(art.verify_url)
            self._pace(1.2)
            driver.wait_settled(idle_ms=1000, max_wait=10.0)
            post_snap = self._inspect(driver)
            self._capture_shot(driver, f"{phase}_after_verify_link")
            after_state = (post_snap.get("auth_state") or {}).get("state", "unknown")
            new_cookies = sorted(set(post_snap.get("auth_cookie_names") or []) - before_cookies)
            self._record_step(
                phase,
                "open_verify_link",
                "ok",
                f"Opened verification link from {art.source} -> {post_snap.get('url')} (auth_state={after_state})",
                url=str(post_snap.get("url") or ""),
            )
            if after_state == "authenticated":
                return "authenticated", post_snap, f"Verified via email link at {post_snap.get('url')} (new_auth_cookies={new_cookies})"
            if self._find_form(post_snap, "login") or any(_SUCCESS_TOAST_RE.search(a) for a in (post_snap.get("alerts") or [])):
                return "created_needs_login", post_snap, f"Email verified via link; ready to sign in at {post_snap.get('url')}"
            # Check if navigating back to origin now reflects authenticated session
            driver.goto(self.normalized_url)
            home_snap = self._inspect(driver)
            if (home_snap.get("auth_state") or {}).get("state") == "authenticated":
                return "authenticated", home_snap, f"Verified via email link; authenticated at {home_snap.get('url')}"
            return "created_needs_login", post_snap, f"Opened verification link; proceeding to verify via login"

        return "failed", snap, "Verification email contained neither usable OTP nor verification link."

    def _google_oauth_phase(self, driver: Any) -> dict[str, Any]:
        """Log in / sign up through the website's 'Continue with Google' / Gmail OAuth button in Chrome."""
        driver.goto(self.normalized_url)
        snap = self._inspect(driver)
        if (snap.get("auth_state") or {}).get("state") == "authenticated" and not self.config.force_login:
            self._capture_shot(driver, "google_session_reused")
            self._record_step(
                "google_oauth",
                "check_existing_session",
                "ok",
                f"Chrome profile '{self.profile}' is already authenticated at {snap.get('url')}",
                url=str(snap.get("url") or ""),
            )
            return {"status": "reused_session", "account": {"origin": self.origin, "email": self.config.gmail_account or ""}, "snapshot": snap}

        google_trig = self._find_google_oauth_trigger(snap)
        if not google_trig:
            # Open login (or signup) surface first to reveal the Google OAuth button / GSI iframe
            _form, snap, _how = self._open_auth_surface(driver, "login", allow_fallback_paths=True)
            google_trig = self._find_google_oauth_trigger(snap)
        if not google_trig:
            driver.goto(self.normalized_url)
            _form, snap, _how = self._open_auth_surface(driver, "signup", allow_fallback_paths=True)
            google_trig = self._find_google_oauth_trigger(snap)

        if not google_trig:
            self._record_step(
                "google_oauth",
                "find_google_button",
                "fail",
                "No Google OAuth / 'Continue with Google' button or GSI iframe found on live website.",
                url=str(snap.get("url") or ""),
            )
            return {"status": "no_google_oauth_button", "account": None, "snapshot": snap}

        self._capture_shot(driver, "google_oauth_trigger")
        self._record_step(
            "google_oauth",
            "click_google_button",
            "ok",
            f"Clicking Google OAuth trigger ({google_trig.get('text') or google_trig.get('tag')!r})",
            url=str(snap.get("url") or ""),
        )

        preferred_gmail = self.config.gmail_account or self.config.email_base or self.mail_fetcher.resolve_default_email_base()
        res = execute_google_oauth_login(
            driver,
            oauth_trigger=google_trig,
            target_origin=self.origin,
            gmail_account=preferred_gmail or None,
            interactive=self.config.interactive,
            interactive_timeout=self.config.interactive_timeout,
            sleep_fn=self._sleep,
            log_fn=self._log,
        )

        status = str(res.get("status") or "failed")
        chosen_email = str(res.get("chosen_email") or preferred_gmail or "")
        if status == "needs_google_profile_signin":
            self._capture_shot(driver, "google_needs_profile_signin")
            self._add_blocker(
                "needs_google_profile_signin",
                f"{res.get('detail')} Run `sf webqa gmail-setup --profile {self.profile}` once (or re-run with --interactive).",
            )
            self._record_step("google_oauth", "google_account_flow", "blocked", str(res.get("detail") or ""))
            return {"status": "needs_google_profile_signin", "account": None}

        if status != "completed":
            self._capture_shot(driver, f"google_oauth_{status}")
            self._record_step("google_oauth", "google_account_flow", "fail", str(res.get("detail") or status))
            return {"status": status, "account": None}

        post_snap = self._inspect(driver)
        self._capture_shot(driver, "google_oauth_post_redirect")
        after_state = (post_snap.get("auth_state") or {}).get("state", "unknown")
        if after_state != "authenticated" and post_snap.get("origin") == self.origin:
            # Reload target home once in case OAuth callback set cookies before client router redirected
            driver.goto(self.normalized_url)
            post_snap = self._inspect(driver)
            after_state = (post_snap.get("auth_state") or {}).get("state", "unknown")

        if after_state == "authenticated":
            oauth_acct = {
                "origin": self.origin,
                "email": chosen_email,
                "username": chosen_email.split("@", 1)[0] if "@" in chosen_email else "",
                "password": "",
                "synthetic": False,
                "status": "active",
                "note": "google_oauth",
                "last_verified_at": utc_now_iso(),
            }
            if chosen_email:
                self.vault.save_account(self.origin, oauth_acct)
            self._record_step(
                "google_oauth",
                "verify_google_oauth",
                "ok",
                f"Authenticated via Google OAuth ({chosen_email or 'active Chrome Google session'}) at {post_snap.get('url')}",
                url=str(post_snap.get("url") or ""),
            )
            return {"status": "authenticated", "account": oauth_acct, "snapshot": post_snap}

        alerts = post_snap.get("alerts") or []
        self._record_step(
            "google_oauth",
            "verify_google_oauth",
            "fail",
            f"Google OAuth returned to {post_snap.get('url')} but auth_state={after_state} (alerts={alerts[:2]})",
            url=str(post_snap.get("url") or ""),
        )
        return {"status": "failed", "account": None, "snapshot": post_snap}

    def _signup_phase(self, driver: Any) -> dict[str, Any]:
        """Stage 2: Automatically create a synthetic test account through the live Chrome UI."""
        if (self.config.auth_provider or "auto").lower() == "google":
            return self._google_oauth_phase(driver)

        driver.goto(self.normalized_url)
        initial_snap = self._inspect(driver)
        if (initial_snap.get("auth_state") or {}).get("state") == "authenticated":
            if self.profile == "web-qa":
                self._try_logout(driver, phase="signup")
            else:
                self._add_blocker(
                    "already_logged_in",
                    f"Profile '{self.profile}' is already authenticated on {self.origin}. "
                    "Re-run with --fresh-context to create a new test account without logging out.",
                )
                self._record_step("signup", "check_session", "blocked", "Protected active session on non-QA profile.")
                return {"status": "already_logged_in", "account": None}

        effective_email_base = self.config.email_base
        if (
            not self.config.email
            and not effective_email_base
            and self.config.use_gmail_alias
            and (self.config.mail_source or "").lower() != "none"
        ):
            resolved_gmail = self.mail_fetcher.resolve_default_email_base()
            if resolved_gmail:
                effective_email_base = resolved_gmail

        account = generate_synthetic_account(
            self.origin,
            email=self.config.email,
            email_base=effective_email_base,
            email_domain=self.config.email_domain,
            username=self.config.username,
            display_name=self.config.display_name,
            password=self.config.password,
        )
        if account.get("password"):
            self._secrets_to_redact.append(str(account["password"]))

        form, snap, entry_method = self._open_auth_surface(driver, "signup")
        if not form:
            gates = snap.get("gates") or {}
            if gates.get("captcha_detected"):
                provs = ", ".join(gates.get("captcha_providers") or [])
                self._add_blocker("captcha_on_signup", f"CAPTCHA detected before signup ({provs}).")
                self._record_step("signup", "open_signup_form", "blocked", f"CAPTCHA gate: {provs}", url=str(snap.get("url") or ""))
                return {"status": "blocked_captcha", "account": None}

            # Probe login surface once (many modern apps combine signup + login via Google OAuth or passwordless email magic-link!)
            lform, lsnap, lmethod = self._open_auth_surface(driver, "login", allow_fallback_paths=True)
            is_magic_link_form = bool(
                lform
                and "email" in (lform.get("field_roles") or [])
                and "password" not in (lform.get("field_roles") or [])
            )

            # In auto/google mode, try Google OAuth first if present; if Chrome profile isn't signed into Google yet
            # AND a passwordless email magic-link form exists on the same page, fall through to magic-link + Gmail!
            if (self.config.auth_provider or "auto").lower() in ("auto", "google"):
                has_google = bool(self._find_google_oauth_trigger(snap) or self._find_google_oauth_trigger(lsnap))
                if has_google:
                    gres = self._google_oauth_phase(driver)
                    if gres.get("status") in ("authenticated", "reused_session") or not is_magic_link_form:
                        return gres
                    # Google profile wasn't signed in yet, but passwordless email magic-link IS available -> clear Google blocker & try magic-link!
                    self.blockers = [b for b in self.blockers if b.get("code") != "needs_google_profile_signin"]
                    for step in self.steps:
                        if step.phase == "google_oauth" and step.status in ("blocked", "fail"):
                            step.status = "warn"
                    driver.goto(self.normalized_url)
                    lform, lsnap, lmethod = self._open_auth_surface(driver, "login", allow_fallback_paths=True)

            if is_magic_link_form and lform is not None:
                form, snap, entry_method = lform, lsnap, f"passwordless_magic_link:{lmethod}"
            else:
                if gates.get("oauth_only_detected"):
                    self._add_blocker("oauth_only", "Site uses OAuth-only signup (no email/password form). Run with --auth-provider google or --interactive.")
                    self._record_step("signup", "open_signup_form", "blocked", "OAuth-only signup detected", url=str(snap.get("url") or ""))
                    return {"status": "needs_oauth", "account": None}
                self._record_step("signup", "open_signup_form", "fail", "Could not discover a signup form from live URL", url=str(snap.get("url") or ""))
                return {"status": "no_signup_form", "account": None}

        self._record_step(
            "signup",
            "open_signup_form",
            "ok",
            f"Opened signup form via {entry_method} | fields={form.get('field_roles')}",
            url=str(snap.get("url") or ""),
        )

        # Pre-submit CAPTCHA guard (NEVER bypass!)
        before_url = str(snap.get("url") or "")
        before_cookies = set(snap.get("auth_cookie_names") or [])
        gates = snap.get("gates") or {}
        already_filled = False
        if gates.get("captcha_detected"):
            provs = ", ".join(gates.get("captcha_providers") or [])
            if self.config.interactive:
                # Fill fields first so human only needs to tick CAPTCHA (and optionally submit) in Chrome
                filled = self._fill_form_fields(driver, form, account, is_signup=True)
                already_filled = True
                self._capture_shot(driver, "signup_waiting_captcha")
                self._record_step(
                    "signup",
                    "fill_signup_form",
                    "ok" if filled else "fail",
                    f"Pre-filled roles={filled} (username={account['username']}) — waiting for human CAPTCHA ({provs}) in Chrome",
                    url=before_url,
                )
                if hasattr(driver, "bring_to_front"):
                    driver.bring_to_front()
                signup_started_epoch = time.time()
                net_mark = driver.telemetry.marker()
                resolved, snap = self._wait_interactive_gate(
                    driver,
                    gate_name="CAPTCHA",
                    prompt=f"CAPTCHA ({provs}) detected on signup form. Please complete it in Chrome.",
                    resolved_predicate=lambda s: (s.get("auth_state") or {}).get("state") == "authenticated"
                    or bool((s.get("gates") or {}).get("captcha_solved"))
                    or not (s.get("gates") or {}).get("captcha_detected")
                    or (str(s.get("url") or "") != before_url and self._find_form(s, "signup") is None),
                )
                if not resolved:
                    self._add_blocker("captcha_timeout", f"Interactive CAPTCHA ({provs}) wait timed out.")
                    self._record_step("signup", "captcha_gate", "blocked", f"Timed out waiting for human CAPTCHA ({provs})")
                    return {"status": "blocked_captcha", "account": None}

                # Check if user ALSO clicked submit themselves and already transitioned!
                post_gate_state = (snap.get("auth_state") or {}).get("state", "unknown")
                if post_gate_state == "authenticated":
                    account["status"] = "active"
                    account["last_verified_at"] = utc_now_iso()
                    self.vault.save_account(self.origin, account)
                    self._capture_shot(driver, "signup_authenticated")
                    self._record_step("signup", "verify_signup", "ok", f"Authenticated interactively at {snap.get('url')}", url=str(snap.get("url") or ""))
                    return {"status": "authenticated", "account": account, "snapshot": snap}
                if str(snap.get("url") or "") != before_url and self._find_form(snap, "login"):
                    account["status"] = "created"
                    self.vault.save_account(self.origin, account)
                    self._capture_shot(driver, "signup_created_needs_login")
                    self._record_step("signup", "verify_signup", "ok", f"Account created interactively; redirected to {snap.get('url')}", url=str(snap.get("url") or ""))
                    return {"status": "created_needs_login", "account": account, "snapshot": snap}
                # Otherwise human solved CAPTCHA on the form — re-find form & submit cleanly!
                refreshed = self._find_form(snap, "signup")
                if refreshed:
                    form = refreshed
            else:
                self._capture_shot(driver, "signup_blocked_captcha")
                self._add_blocker("captcha_on_signup", f"CAPTCHA ({provs}) blocks automated signup. Re-run with --interactive to solve manually in Chrome.")
                self._record_step("signup", "captcha_gate", "blocked", f"Stopped cleanly at CAPTCHA ({provs})", url=str(snap.get("url") or ""))
                return {"status": "blocked_captcha", "account": None}

        if not already_filled:
            before_url = str(snap.get("url") or "")
            before_cookies = set(snap.get("auth_cookie_names") or [])
            filled = self._fill_form_fields(driver, form, account, is_signup=True)
            self._capture_shot(driver, "signup_filled")
            self._record_step(
                "signup",
                "fill_signup_form",
                "ok" if filled else "fail",
                f"Filled roles={filled} for email={account['email']}",
                url=before_url,
            )
            if not filled:
                return {"status": "failed", "account": None}

        signup_started_epoch = time.time()
        net_mark = driver.telemetry.marker()
        submit_how = self._submit_form(driver, form)
        self._record_step("signup", "submit_signup", "ok", f"Submitted ({submit_how})", url=before_url)

        # Handle 2-step signup if Step 1 was email-only and Step 2 now shows password
        if "password" not in filled:
            self._pace(1.0)
            driver.wait_settled(idle_ms=800, max_wait=6.0)
            step2_snap = self._inspect(driver)
            step2_form = self._find_form(step2_snap, "signup") or self._find_form(step2_snap, "login")
            if step2_form and "password" in (step2_form.get("field_roles") or []):
                filled2 = self._fill_form_fields(driver, step2_form, account, is_signup=True)
                self._record_step("signup", "fill_signup_step2", "ok", f"Completed 2-step fields={filled2}", url=str(step2_snap.get("url") or ""))
                net_mark = driver.telemetry.marker()
                self._submit_form(driver, step2_form)

        outcome, post_snap, detail = self._check_post_submit_outcome(
            driver,
            before_url=before_url,
            before_cookies=before_cookies,
            net_mark=net_mark,
            phase="signup",
        )
        self._capture_shot(driver, f"signup_{outcome}")

        if outcome == "authenticated":
            account["status"] = "active"
            account["last_verified_at"] = utc_now_iso()
            self.vault.save_account(self.origin, account)
            self._record_step("signup", "verify_signup", "ok", detail, url=str(post_snap.get("url") or ""))
            return {"status": "authenticated", "account": account, "snapshot": post_snap}

        if outcome == "created_needs_login":
            account["status"] = "created"
            self.vault.save_account(self.origin, account)
            self._record_step("signup", "verify_signup", "ok", detail, url=str(post_snap.get("url") or ""))
            return {"status": "created_needs_login", "account": account, "snapshot": post_snap}

        if outcome == "needs_email_verification":
            account["status"] = "pending_verification"
            account["note"] = detail
            self.vault.save_account(self.origin, account)

            # Automatic Gmail OTP / verification-link completion
            v_status, v_snap, v_detail = self._complete_email_verification(
                driver,
                account=account,
                snap=post_snap,
                started_epoch=signup_started_epoch,
                phase="signup",
            )
            if v_status == "authenticated":
                account["status"] = "active"
                account["note"] = "verified_via_mail"
                account["last_verified_at"] = utc_now_iso()
                self.vault.save_account(self.origin, account)
                self._record_step("signup", "verify_signup", "ok", v_detail, url=str(v_snap.get("url") or ""))
                return {"status": "authenticated", "account": account, "snapshot": v_snap}
            if v_status == "created_needs_login":
                account["status"] = "verified"
                account["note"] = "verified_via_mail"
                self.vault.save_account(self.origin, account)
                self._record_step("signup", "verify_signup", "ok", v_detail, url=str(v_snap.get("url") or ""))
                return {"status": "created_needs_login", "account": account, "snapshot": v_snap}

            if self.config.interactive:
                resolved, post_snap = self._wait_interactive_gate(
                    driver,
                    gate_name="EMAIL_VERIFICATION",
                    prompt=f"Email verification / OTP required for {account['email']} ({v_detail}). Complete verification in Chrome.",
                    resolved_predicate=lambda s: (s.get("auth_state") or {}).get("state") == "authenticated",
                )
                if resolved:
                    account["status"] = "active"
                    account["last_verified_at"] = utc_now_iso()
                    self.vault.save_account(self.origin, account)
                    self._record_step("signup", "interactive_email_verify", "ok", "Verified interactively in Chrome", url=str(post_snap.get("url") or ""))
                    return {"status": "authenticated", "account": account, "snapshot": post_snap}
            self._add_blocker(
                "needs_email_verification",
                f"Account created for {account['email']} but email verification did not complete ({v_detail}). "
                "Verify Gmail connection via `sf webqa gmail-status` or pass --email-base <your@gmail.com> --interactive.",
            )
            self._record_step("signup", "verify_signup", "blocked", f"{detail} | auto_mail={v_detail}", url=str(v_snap.get("url") or ""))
            return {"status": "needs_email_verification", "account": account, "snapshot": v_snap}

        if outcome == "blocked_captcha":
            self._add_blocker("captcha_post_signup", f"CAPTCHA challenge triggered on signup submit: {detail}")
            self._record_step("signup", "verify_signup", "blocked", detail, url=str(post_snap.get("url") or ""))
            return {"status": "blocked_captcha", "account": None, "snapshot": post_snap}

        self._record_step("signup", "verify_signup", "fail", detail, url=str(post_snap.get("url") or ""))
        return {"status": outcome, "account": None, "snapshot": post_snap}

    def _login_phase(
        self,
        driver: Any,
        *,
        explicit_account: dict[str, Any] | None = None,
        allow_auto_register: bool = False,
    ) -> dict[str, Any]:
        """Stage 3: Reuse existing Chrome session OR auto-login via Email/Password or Google OAuth."""
        if (self.config.auth_provider or "auto").lower() == "google" and explicit_account is None:
            return self._google_oauth_phase(driver)

        driver.goto(self.normalized_url)
        snap = self._inspect(driver)
        cur_state = (snap.get("auth_state") or {}).get("state", "unknown")

        if cur_state == "authenticated" and not self.config.force_login:
            self._capture_shot(driver, "session_reused")
            self._record_step(
                "login",
                "check_existing_session",
                "ok",
                f"Chrome profile '{self.profile}' is already logged in at {snap.get('url')}",
                url=str(snap.get("url") or ""),
            )
            return {"status": "reused_session", "account": explicit_account or self.vault.get_latest_account(self.origin, include_secrets=False), "snapshot": snap}

        # Resolve credentials (never hardcoded in code)
        creds: dict[str, Any] | None = explicit_account
        used_vault_creds = False
        if creds is None and self.config.email and self.config.password:
            creds = {
                "origin": self.origin,
                "email": self.config.email,
                "username": self.config.username or self.config.email,
                "password": self.config.password,
            }
        if creds is None:
            creds = self.vault.get_latest_account(self.origin, include_secrets=True)
            if creds is not None:
                used_vault_creds = True

        # If latest vault account was Google OAuth (no password), drive Google OAuth directly in auto/google mode
        if (
            creds is not None
            and creds.get("note") == "google_oauth"
            and not creds.get("password")
            and (self.config.auth_provider or "auto").lower() in ("auto", "google")
        ):
            return self._google_oauth_phase(driver)

        if creds is None:
            if allow_auto_register:
                self._record_step("login", "resolve_credentials", "ok", "No saved test account for origin; switching to auto-signup.")
                signup_res = self._signup_phase(driver)
                if signup_res.get("status") == "authenticated":
                    return signup_res
                if signup_res.get("status") == "created_needs_login" and signup_res.get("account"):
                    creds = signup_res["account"]
                    used_vault_creds = False
                else:
                    return signup_res
            else:
                self._add_blocker(
                    "no_credentials",
                    f"No saved test account for {self.origin}. Pass --email/--password, --auto-register, or run `sf webqa signup {self.normalized_url}` first.",
                )
                self._record_step("login", "resolve_credentials", "blocked", f"No credentials available for {self.origin}")
                return {"status": "no_credentials", "account": None}

        if creds.get("password"):
            self._secrets_to_redact.append(str(creds["password"]))

        form, snap, entry_method = self._open_auth_surface(driver, "login")
        if not form:
            gates = snap.get("gates") or {}
            if gates.get("captcha_detected"):
                provs = ", ".join(gates.get("captcha_providers") or [])
                self._add_blocker("captcha_on_login", f"CAPTCHA detected on login ({provs}).")
                self._record_step("login", "open_login_form", "blocked", f"CAPTCHA gate: {provs}", url=str(snap.get("url") or ""))
                return {"status": "blocked_captcha", "account": creds}
            if (self.config.auth_provider or "auto").lower() in ("auto", "google") and self._find_google_oauth_trigger(snap):
                return self._google_oauth_phase(driver)
            if gates.get("oauth_only_detected"):
                if self.config.interactive:
                    resolved, snap = self._wait_interactive_gate(
                        driver,
                        gate_name="OAUTH_LOGIN",
                        prompt="Site uses OAuth-only login. Complete OAuth sign-in in the open Chrome window.",
                        resolved_predicate=lambda s: (s.get("auth_state") or {}).get("state") == "authenticated",
                    )
                    if resolved:
                        self._record_step("login", "interactive_oauth", "ok", "OAuth login completed interactively in Chrome", url=str(snap.get("url") or ""))
                        return {"status": "authenticated", "account": creds, "snapshot": snap}
                self._add_blocker("oauth_only", "OAuth-only login wall detected. Re-run with --auth-provider google or --interactive.")
                self._record_step("login", "open_login_form", "blocked", "OAuth-only login wall detected", url=str(snap.get("url") or ""))
                return {"status": "needs_oauth", "account": creds}
            self._record_step("login", "open_login_form", "fail", "Could not find login form from live URL", url=str(snap.get("url") or ""))
            return {"status": "no_login_form", "account": creds}

        self._record_step(
            "login",
            "open_login_form",
            "ok",
            f"Opened login form via {entry_method} | fields={form.get('field_roles')}",
            url=str(snap.get("url") or ""),
        )

        gates = snap.get("gates") or {}
        if gates.get("captcha_detected"):
            provs = ", ".join(gates.get("captcha_providers") or [])
            if not self.config.interactive:
                self._capture_shot(driver, "login_blocked_captcha")
                self._add_blocker("captcha_on_login", f"CAPTCHA ({provs}) detected on login form. Re-run with --interactive to solve manually.")
                self._record_step("login", "captcha_gate", "blocked", f"Stopped cleanly at CAPTCHA ({provs})", url=str(snap.get("url") or ""))
                return {"status": "blocked_captcha", "account": creds}

        before_url = str(snap.get("url") or "")
        before_cookies = set(snap.get("auth_cookie_names") or [])
        filled = self._fill_form_fields(driver, form, creds, is_signup=False)
        self._capture_shot(driver, "login_filled")
        self._record_step(
            "login",
            "fill_login_form",
            "ok" if filled else "fail",
            f"Filled roles={filled} for email={creds.get('email')}",
            url=before_url,
        )
        if not filled:
            return {"status": "failed", "account": creds}

        if gates.get("captcha_detected") and self.config.interactive:
            resolved, post_snap = self._wait_interactive_gate(
                driver,
                gate_name="CAPTCHA_LOGIN",
                prompt=f"CAPTCHA detected on login form for {creds.get('email')}. Solve & submit in Chrome.",
                resolved_predicate=lambda s: (s.get("auth_state") or {}).get("state") == "authenticated",
            )
            if resolved:
                self.vault.update_status(self.origin, str(creds.get("email") or ""), "active", verified=True)
                self._record_step("login", "interactive_captcha_login", "ok", "Logged in after manual CAPTCHA", url=str(post_snap.get("url") or ""))
                return {"status": "authenticated", "account": creds, "snapshot": post_snap}
            self._add_blocker("captcha_timeout", "Timed out waiting for manual CAPTCHA completion.")
            return {"status": "blocked_captcha", "account": creds}

        login_started_epoch = time.time()
        net_mark = driver.telemetry.marker()
        submit_how = self._submit_form(driver, form)
        self._record_step("login", "submit_login", "ok", f"Submitted ({submit_how})", url=before_url)

        # Handle 2-step login (email first -> Continue -> password)
        if "password" not in filled:
            self._pace(1.0)
            driver.wait_settled(idle_ms=800, max_wait=6.0)
            step2_snap = self._inspect(driver)
            step2_form = self._find_form(step2_snap, "login")
            if step2_form and "password" in (step2_form.get("field_roles") or []):
                filled2 = self._fill_form_fields(driver, step2_form, creds, is_signup=False)
                self._record_step("login", "fill_login_step2", "ok", f"Completed 2-step login fields={filled2}", url=str(step2_snap.get("url") or ""))
                net_mark = driver.telemetry.marker()
                self._submit_form(driver, step2_form)

        outcome, post_snap, detail = self._check_post_submit_outcome(
            driver,
            before_url=before_url,
            before_cookies=before_cookies,
            net_mark=net_mark,
            phase="login",
        )
        self._capture_shot(driver, f"login_{outcome}")

        if outcome == "authenticated":
            if creds.get("email"):
                self.vault.update_status(self.origin, str(creds["email"]), "active", verified=True)
            self._record_step("login", "verify_login", "ok", detail, url=str(post_snap.get("url") or ""))
            return {"status": "authenticated", "account": creds, "snapshot": post_snap}

        if outcome == "needs_email_verification":
            v_status, v_snap, v_detail = self._complete_email_verification(
                driver,
                account=creds,
                snap=post_snap,
                started_epoch=login_started_epoch,
                phase="login",
            )
            if v_status == "authenticated":
                if creds.get("email"):
                    self.vault.update_status(self.origin, str(creds["email"]), "active", verified=True)
                self._record_step("login", "verify_login", "ok", v_detail, url=str(v_snap.get("url") or ""))
                return {"status": "authenticated", "account": creds, "snapshot": v_snap}
            self._add_blocker("needs_otp_or_verify", f"Login requires OTP / email verification ({v_detail}).")
            self._record_step("login", "verify_login", "blocked", f"{detail} | auto_mail={v_detail}", url=str(v_snap.get("url") or ""))
            return {"status": "needs_email_verification", "account": creds, "snapshot": v_snap}

        if outcome == "blocked_captcha":
            self._add_blocker("captcha_post_login", f"CAPTCHA triggered on login: {detail}")
            self._record_step("login", "verify_login", "blocked", detail, url=str(post_snap.get("url") or ""))
            return {"status": "blocked_captcha", "account": creds, "snapshot": post_snap}

        # Auto-recovery if stale vault account failed: try fresh signup or Google OAuth in `auto` mode
        if used_vault_creds and allow_auto_register and outcome == "failed":
            self._record_step(
                "login",
                "vault_fallback",
                "warn",
                f"Saved vault credentials failed ({detail}); attempting fresh auto-signup recovery.",
                url=str(post_snap.get("url") or ""),
            )
            signup_res = self._signup_phase(driver)
            if signup_res.get("status") == "authenticated":
                return signup_res
            if signup_res.get("status") == "created_needs_login" and signup_res.get("account"):
                return self._login_phase(driver, explicit_account=signup_res["account"], allow_auto_register=False)
            if signup_res.get("status") in ("blocked_captcha", "needs_email_verification", "needs_google_profile_signin", "needs_oauth"):
                return signup_res

        if (self.config.auth_provider or "auto").lower() == "auto" and self._find_google_oauth_trigger(post_snap):
            self._record_step(
                "login",
                "google_oauth_fallback",
                "warn",
                f"Email/password login did not complete ({detail}); falling back to Google OAuth.",
                url=str(post_snap.get("url") or ""),
            )
            return self._google_oauth_phase(driver)

        self._record_step("login", "verify_login", "fail", detail, url=str(post_snap.get("url") or ""))
        return {"status": outcome, "account": creds, "snapshot": post_snap}

    def _onboarding_phase(
        self,
        driver: Any,
        account: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Automatically detect and complete post-auth onboarding wizards/modals (URL-only black-box)."""
        if not self.config.auto_onboarding:
            return {"detected": False, "status": "disabled", "steps_completed": 0, "fields_filled": [], "final_url": ""}
        eff_account = dict(account or {})
        if not eff_account.get("email"):
            default_email = (
                self.config.gmail_account
                or self.config.email_base
                or self.mail_fetcher.resolve_default_email_base()
                or ""
            )
            if default_email:
                eff_account["email"] = default_email
        return complete_onboarding_flow(
            driver,
            origin=self.origin,
            account=eff_account,
            onboarding_profile=self.config.onboarding_profile,
            max_steps=self.config.onboarding_max_steps,
            pace_fn=self._pace,
            record_step_fn=self._record_step,
            capture_shot_fn=self._capture_shot,
            add_blocker_fn=self._add_blocker,
        )

    def _refresh_post_auth_blueprint(
        self,
        driver: Any,
        blueprint: dict[str, Any] | None,
    ) -> str:
        """Re-inspect the live authenticated post-onboarding workspace and enrich blueprint nav_links & final_url."""
        try:
            driver.wait_settled(idle_ms=800, max_wait=5.0)
            post_snap = self._inspect(driver)
        except Exception:
            return ""
        # If post-onboarding landed on a deep item/task page and a primary Dashboard/Overview nav link exists,
        # navigate there so downstream REA/capture gets the canonical workspace overview!
        cur_path = str(post_snap.get("pathname") or "")
        post_nav = list(post_snap.get("nav_links") or [])
        if post_nav and not re.search(r"/(overview|dashboard|home)(?:/|$)", cur_path, re.I):
            for item in post_nav:
                if not isinstance(item, dict) or not item.get("in_nav"):
                    continue
                p = str(item.get("pathname") or "")
                t = str(item.get("text") or "").strip().lower()
                if re.search(r"/(overview|dashboard)(?:/|$)", p, re.I) or t in ("dashboard", "overview", "tổng quan"):
                    target_ov = str(item.get("url") or "")
                    if target_ov.startswith(("http://", "https://")):
                        try:
                            driver.goto(target_ov)
                            self._pace(0.8)
                            driver.wait_settled(idle_ms=900, max_wait=6.0)
                            post_snap = self._inspect(driver)
                            post_nav = list(post_snap.get("nav_links") or []) or post_nav
                        except Exception:
                            pass
                    break
        live_url = str(post_snap.get("url") or "").strip()
        if isinstance(blueprint, dict):
            if live_url:
                blueprint["post_auth_url"] = live_url
            if post_snap.get("title"):
                blueprint["post_auth_title"] = str(post_snap.get("title") or "")
            if post_nav:
                seen_paths: set[str] = set()
                merged: list[dict[str, Any]] = []
                # Put authenticated workspace links FIRST, ahead of pre-login legal links (/terms, /privacy)
                for item in post_nav + list(blueprint.get("nav_links") or []):
                    if not isinstance(item, dict):
                        continue
                    p = str(item.get("pathname") or "").strip()
                    if p and p not in seen_paths:
                        seen_paths.add(p)
                        merged.append(item)
                blueprint["nav_links"] = merged[:40]
        return live_url

    def _reload_persistence_check(self, driver: Any) -> bool:
        """Verify authenticated session survives a full page reload (F5)."""
        driver.reload()
        snap = self._inspect(driver)
        self._capture_shot(driver, "after_reload")
        state = (snap.get("auth_state") or {}).get("state", "unknown")
        persisted = state == "authenticated" or (
            not _AUTH_PATH_RE.search(str(snap.get("pathname") or ""))
            and not any(f.get("form_kind") == "login" for f in (snap.get("forms") or []))
            and bool(snap.get("auth_cookie_names") or (snap.get("auth_state") or {}).get("local_storage_auth_keys"))
        )
        self._record_step(
            "session",
            "reload_persistence",
            "ok" if persisted else "warn",
            f"Reloaded {snap.get('url')} -> auth_state={state}, persisted={persisted}",
            url=str(snap.get("url") or ""),
        )
        return persisted

    def _run_scenario(self, driver: Any, scenario_path: str) -> int:
        """Execute declarative user-level black-box scenario steps from JSON file."""
        p = ensure_non_project_path(scenario_path, self.sf_root)
        raw = json.loads(p.read_text(encoding="utf-8"))
        steps = raw.get("steps") if isinstance(raw, dict) else raw
        if not isinstance(steps, list):
            raise ValueError("Scenario JSON must be a list of steps or an object with a 'steps' array.")
        executed = 0
        for idx, step in enumerate(steps, 1):
            if not isinstance(step, dict):
                continue
            op = str(step.get("action") or "").strip().lower()
            executed += 1
            if op == "goto":
                target = str(step.get("url") or "")
                full_url = target if target.startswith(("http://", "https://")) else urljoin(self.origin, target)
                validate_target_url(full_url)
                driver.goto(full_url)
                self._record_step("scenario", f"step_{idx}_goto", "ok", f"Navigated to {full_url}", url=full_url)
            elif op == "click_text":
                txt = str(step.get("text") or "")
                res = driver.click_text(txt, exact=bool(step.get("exact", False)))
                self._pace(0.7)
                driver.wait_settled(idle_ms=700, max_wait=5.0)
                self._record_step("scenario", f"step_{idx}_click_text", "ok" if res.get("ok") else "fail", f"click_text({txt!r}) -> {res.get('ok')}")
            elif op == "click":
                sel = str(step.get("selector") or "")
                res = driver.click_selector(sel)
                self._pace(0.7)
                driver.wait_settled(idle_ms=700, max_wait=5.0)
                self._record_step("scenario", f"step_{idx}_click", "ok" if res.get("ok") else "fail", f"click({sel!r}) -> {res.get('ok')}")
            elif op == "fill":
                sel = str(step.get("selector") or "")
                val = str(step.get("value") or "")
                res = driver.fill_selector(sel, val)
                self._record_step("scenario", f"step_{idx}_fill", "ok" if res.get("ok") else "fail", f"fill({sel!r}) -> {res.get('ok')}")
            elif op == "press":
                key = str(step.get("key") or "Enter")
                driver.press_key(key)
                self._pace(0.6)
                driver.wait_settled(idle_ms=700, max_wait=5.0)
                self._record_step("scenario", f"step_{idx}_press", "ok", f"Pressed {key}")
            elif op == "wait":
                self._sleep(max(0.1, min(15.0, float(step.get("seconds") or 1.0))))
                self._record_step("scenario", f"step_{idx}_wait", "ok", f"Waited {step.get('seconds', 1.0)}s")
            elif op == "reload":
                driver.reload()
                self._record_step("scenario", f"step_{idx}_reload", "ok", "Reloaded page")
            elif op == "screenshot":
                lbl = str(step.get("label") or f"scenario_{idx}")
                rel = self._capture_shot(driver, lbl)
                self._record_step("scenario", f"step_{idx}_screenshot", "ok" if rel else "warn", f"Saved {rel}")
            elif op == "assert_text":
                expected = str(step.get("text") or "")
                snap = self._inspect(driver)
                haystack = (snap.get("body_text_sample") or "") + " " + (snap.get("title") or "")
                ok = expected.lower() in haystack.lower()
                self._record_step("scenario", f"step_{idx}_assert_text", "ok" if ok else "fail", f"Expected text {expected!r} -> found={ok}", url=str(snap.get("url") or ""))
            elif op == "assert_url_contains":
                sub = str(step.get("value") or "")
                snap = self._inspect(driver)
                ok = sub.lower() in str(snap.get("url") or "").lower()
                self._record_step("scenario", f"step_{idx}_assert_url", "ok" if ok else "fail", f"Expected URL to contain {sub!r} -> {ok}", url=str(snap.get("url") or ""))
            elif op == "assert_no_errors":
                snap = self._inspect(driver)
                exp = driver.telemetry.export()
                overlay = (snap.get("error_overlay") or {}).get("detected", False)
                err_cnt = len(exp.get("console_errors") or []) + len(exp.get("page_exceptions") or [])
                ok = (not overlay) and (err_cnt == 0)
                self._record_step(
                    "scenario",
                    f"step_{idx}_assert_no_errors",
                    "ok" if ok else "fail",
                    f"overlay={overlay}, console_or_js_errors={err_cnt}",
                    url=str(snap.get("url") or ""),
                )
            else:
                self._record_step("scenario", f"step_{idx}_unknown", "warn", f"Unsupported scenario action: {op!r}")
        return executed

    def _explore_phase(self, driver: Any) -> dict[str, int]:
        """Stage 4: Safe autonomous black-box UI exploration (never clicks destructive/financial controls)."""
        pages_explored = 0
        actions_executed = 0

        if self.config.scenario_path:
            actions_executed += self._run_scenario(driver, self.config.scenario_path)

        max_pages = max(0, int(self.config.max_pages))
        max_actions = max(0, int(self.config.max_actions_per_page))
        if max_pages == 0:
            return {"pages_explored": 0, "actions_executed": actions_executed}

        current_snap = self._inspect(driver)
        visited_urls: set[str] = set()
        queue: list[tuple[str, str]] = [(str(current_snap.get("url") or self.normalized_url), "home")]
        for link in (current_snap.get("explore_targets") or {}).get("nav_links") or []:
            u = str(link.get("url") or "")
            if u and urlparse(u).scheme in ("http", "https"):
                queue.append((u, str(link.get("text") or link.get("pathname") or "route")))

        while queue and pages_explored < max_pages:
            target_url, label = queue.pop(0)
            norm_key = urlparse(target_url).path.rstrip("/") or "/"
            if norm_key in visited_urls:
                continue
            visited_urls.add(norm_key)
            pages_explored += 1

            mark = driver.telemetry.marker()
            if pages_explored > 1:
                try:
                    driver.goto(target_url)
                except Exception as exc:
                    self._record_step("explore", f"visit_{label}", "fail", f"Navigation failed: {exc}", url=target_url)
                    continue
                self._pace(0.7)

            snap = self._inspect(driver)
            delta = driver.telemetry.delta_since(mark)
            overlay = snap.get("error_overlay") or {}
            page_ok = not overlay.get("detected") and len(delta["page_exceptions"]) == 0
            self._capture_shot(driver, f"explore_{pages_explored}_{label[:18]}")
            self._record_step(
                "explore",
                f"visit_page_{pages_explored}",
                "ok" if page_ok else "warn",
                f"Visited {snap.get('pathname')} ({label}) | overlay={overlay.get('reasons') or 'none'} "
                f"| js_exc={len(delta['page_exceptions'])} | http_err={len(delta['network_errors'])}",
                url=str(snap.get("url") or target_url),
            )

            # Discover additional same-origin nav links from the visited page
            for link in (snap.get("explore_targets") or {}).get("nav_links") or []:
                u = str(link.get("url") or "")
                k = urlparse(u).path.rstrip("/") or "/"
                if u and k not in visited_urls and len(queue) < max_pages * 3:
                    queue.append((u, str(link.get("text") or link.get("pathname") or "route")))

            # Safe in-page interactions (tabs + harmless search input)
            per_page_actions = 0
            explore_targets = snap.get("explore_targets") or {}
            for tab in (explore_targets.get("tabs") or []):
                if per_page_actions >= max_actions:
                    break
                if tab.get("selected"):
                    continue
                res = driver.click_selector(tab["selector"])
                if res.get("ok"):
                    per_page_actions += 1
                    actions_executed += 1
                    self._pace(0.6)
                    driver.wait_settled(idle_ms=600, max_wait=4.0)
                    self._record_step("explore", "switch_tab", "ok", f"Clicked tab {tab.get('text')!r}", url=str(snap.get("url") or ""))

            if per_page_actions < max_actions and (explore_targets.get("search_inputs") or []):
                search = explore_targets["search_inputs"][0]
                query = self.config.search_query or ("EURUSD" if "trade" in self.site_slug else "hello")
                res = driver.fill_selector(search["selector"], query)
                if res.get("ok"):
                    per_page_actions += 1
                    actions_executed += 1
                    driver.press_key("Enter")
                    self._pace(0.8)
                    driver.wait_settled(idle_ms=600, max_wait=4.0)
                    self._capture_shot(driver, f"explore_{pages_explored}_search")
                    self._record_step("explore", "test_search", "ok", f"Typed harmless search probe {query!r}", url=str(snap.get("url") or ""))

            # For single-page apps with toolbars/drawers and few nav links, safely exercise non-destructive buttons
            for sbtn in (explore_targets.get("safe_buttons") or []):
                if per_page_actions >= max_actions:
                    break
                if sbtn.get("in_modal"):
                    continue
                res = driver.click_selector(sbtn["selector"])
                if res.get("ok"):
                    per_page_actions += 1
                    actions_executed += 1
                    self._pace(0.6)
                    driver.wait_settled(idle_ms=500, max_wait=3.0)
                    after_btn = self._inspect(driver)
                    self._capture_shot(driver, f"explore_{pages_explored}_btn_{per_page_actions}")
                    self._record_step(
                        "explore",
                        "click_safe_control",
                        "ok",
                        f"Interacted safely with {sbtn.get('text')!r} (modal_open={after_btn.get('has_open_modal')})",
                        url=str(after_btn.get("url") or ""),
                    )
                    if after_btn.get("has_open_modal"):
                        driver.press_key("Escape")
                        self._pace(0.4)

        return {"pages_explored": pages_explored, "actions_executed": actions_executed}

    def _logout_and_relogin_roundtrip(self, driver: Any, account: dict[str, Any] | None) -> bool:
        """Optional Stage 5: Verify logout -> unauthenticated -> re-login -> authenticated."""
        is_google = (
            (self.config.auth_provider or "auto").lower() == "google"
            or (account or {}).get("note") == "google_oauth"
        )
        creds = dict(account) if account else None
        if not is_google:
            if not creds or not creds.get("password") or creds.get("password") == "<REDACTED>":
                vault_acct = self.vault.get_latest_account(self.origin, include_secrets=True)
                if vault_acct and vault_acct.get("password"):
                    creds = vault_acct
            if not creds or not creds.get("email") or not creds.get("password") or creds.get("password") == "<REDACTED>":
                self._record_step("roundtrip", "logout_relogin", "skipped", "No full credentials available for re-login roundtrip.")
                return False
            self._secrets_to_redact.append(str(creds["password"]))

        logged_out = self._try_logout(driver, phase="roundtrip")
        self._capture_shot(driver, "after_logout")
        if not logged_out:
            self._record_step("roundtrip", "find_logout", "warn", "No visible logout trigger found or still authenticated; skipping re-login.")
            return False

        prev_force = self.config.force_login
        self.config.force_login = True
        try:
            if is_google:
                relogin_res = self._google_oauth_phase(driver)
            else:
                relogin_res = self._login_phase(driver, explicit_account=creds, allow_auto_register=False)
        finally:
            self.config.force_login = prev_force

        ok = relogin_res.get("status") == "authenticated"
        self._record_step("roundtrip", "relogin", "ok" if ok else "fail", f"Re-login status={relogin_res.get('status')}")
        return ok

    def execute(self) -> dict[str, Any]:
        """Run the configured Black-Box Chrome Web QA Flow and write full evidence artifacts."""
        started_at = utc_now_iso()
        t0 = time.monotonic()

        # Protect user's personal sessions when running `signup` on non-qa profiles if already logged in
        # (Note: Google OAuth needs the profile's existing Google session, so don't force incognito for google provider)
        effective_fresh_context = bool(self.config.fresh_context)
        if (
            self.config.mode == "signup"
            and self.profile != "web-qa"
            and not self.config.fresh_context
            and (self.config.auth_provider or "auto").lower() != "google"
        ):
            effective_fresh_context = True

        blueprint: dict[str, Any] | None = None
        initial_auth_state = "unknown"
        final_auth_state = "unknown"
        active_account: dict[str, Any] | None = None
        reload_persisted: bool | None = None
        explore_stats = {"pages_explored": 0, "actions_executed": 0}
        roundtrip_ok: bool | None = None
        telemetry_export: dict[str, Any] = {}
        fatal_error: str | None = None
        auth_outcome = ""
        live_tab_ready = False
        final_url = ""
        onboarding_res: dict[str, Any] = {"detected": False, "status": "not_needed", "steps_completed": 0, "fields_filled": []}

        try:
            with self._driver_factory(
                profile=self.profile,
                sf_root=self.sf_root,
                fresh_context=effective_fresh_context,
                keep_open=self.config.keep_open,
                viewport=self.config.viewport,
            ) as driver:
                mode = self.config.mode.lower().strip()

                if mode == "discover":
                    blueprint = self._discover_phase(driver)
                    initial_auth_state = str(blueprint.get("initial_auth_state") or "unknown")
                    final_auth_state = initial_auth_state
                    live_tab_ready = not bool(self.blockers)

                elif mode == "signup":
                    blueprint = self._discover_phase(driver)
                    initial_auth_state = str(blueprint.get("initial_auth_state") or "unknown")
                    sres = self._signup_phase(driver)
                    active_account = sres.get("account")
                    auth_outcome = str(sres.get("status") or "")
                    if sres.get("status") == "created_needs_login" and active_account:
                        lres = self._login_phase(driver, explicit_account=active_account, allow_auto_register=False)
                        auth_outcome = str(lres.get("status") or auth_outcome)
                        if lres.get("status") == "authenticated":
                            onboarding_res = self._onboarding_phase(driver, active_account)
                            reload_persisted = self._reload_persistence_check(driver)
                    elif sres.get("status") == "authenticated":
                        onboarding_res = self._onboarding_phase(driver, active_account)
                        reload_persisted = self._reload_persistence_check(driver)
                    final_auth_state = str((self._inspect(driver).get("auth_state") or {}).get("state", "unknown"))
                    live_tab_ready = final_auth_state == "authenticated"

                elif mode == "login":
                    lres = self._login_phase(driver, allow_auto_register=self.config.auto_register)
                    active_account = lres.get("account")
                    auth_outcome = str(lres.get("status") or "")
                    if lres.get("status") in ("authenticated", "reused_session"):
                        onboarding_res = self._onboarding_phase(driver, active_account)
                        reload_persisted = self._reload_persistence_check(driver)
                        live_tab_ready = True
                    final_auth_state = str((self._inspect(driver).get("auth_state") or {}).get("state", "unknown"))

                elif mode == "ensure_auth":
                    blueprint = self._discover_phase(driver)
                    initial_auth_state = str(blueprint.get("initial_auth_state") or "unknown")
                    landing_path = urlparse(str(blueprint.get("landing_url") or self.normalized_url)).path or "/"
                    on_auth_wall = bool(_AUTH_PATH_RE.search(landing_path))
                    has_auth_surface = bool(
                        (blueprint.get("login_field_roles") or [])
                        or (blueprint.get("signup_field_roles") or [])
                        or (blueprint.get("oauth_providers") or [])
                    )

                    if self.blockers:
                        auth_outcome = "blocked"
                    elif initial_auth_state == "authenticated" and not self.config.force_login:
                        active_account = self.vault.get_latest_account(self.origin, include_secrets=False)
                        onboarding_res = self._onboarding_phase(driver, active_account)
                        if self.blockers:
                            auth_outcome = "blocked"
                            live_tab_ready = False
                        else:
                            reload_persisted = self._reload_persistence_check(driver)
                            final_url = self._refresh_post_auth_blueprint(driver, blueprint) or str(blueprint.get("landing_url") or self.normalized_url)
                            self._record_step(
                                "login",
                                "check_existing_session",
                                "ok",
                                f"Chrome profile '{self.profile}' is already authenticated on {self.origin}.",
                                url=final_url,
                            )
                            auth_outcome = "reused_session"
                            live_tab_ready = True
                    elif not has_auth_surface and not self.config.require_auth and not on_auth_wall and not self.config.signup_new:
                        self._record_step(
                            "auth",
                            "detect_auth_requirement",
                            "ok",
                            "No login wall or auth surface detected on live URL; keeping public tab ready.",
                            url=str(blueprint.get("landing_url") or self.normalized_url),
                        )
                        auth_outcome = "public_no_auth_needed"
                        live_tab_ready = True
                    else:
                        if self.config.signup_new:
                            sres = self._signup_phase(driver)
                            active_account = sres.get("account")
                            if sres.get("status") == "created_needs_login" and active_account:
                                auth_res = self._login_phase(driver, explicit_account=active_account, allow_auto_register=False)
                            else:
                                auth_res = sres
                        else:
                            auth_res = self._login_phase(driver, allow_auto_register=self.config.auto_register)
                            active_account = auth_res.get("account")

                        st = str(auth_res.get("status") or "failed")
                        if st in ("authenticated", "reused_session"):
                            onboarding_res = self._onboarding_phase(driver, active_account)
                            if self.blockers:
                                auth_outcome = "blocked"
                                live_tab_ready = False
                            else:
                                reload_persisted = self._reload_persistence_check(driver)
                                cur_snap = self._inspect(driver)
                                if cur_snap.get("origin") != self.origin or _AUTH_PATH_RE.search(str(cur_snap.get("pathname") or "")):
                                    driver.goto(self.normalized_url)
                                final_url = self._refresh_post_auth_blueprint(driver, blueprint) or str(cur_snap.get("url") or self.normalized_url)
                                auth_outcome = st
                                live_tab_ready = True
                        elif not self.config.require_auth and not on_auth_wall:
                            # Public app had an optional login link that couldn't auto-complete; return cleanly to public app
                            self.blockers.clear()
                            for step in self.steps:
                                if step.status in ("fail", "blocked"):
                                    step.status = "warn"
                            driver.goto(self.normalized_url)
                            self._record_step(
                                "auth",
                                "public_fallback",
                                "warn",
                                f"Optional auth did not complete ({st}) on public URL; continuing with live public tab.",
                                url=self.normalized_url,
                            )
                            auth_outcome = "public_no_auth_needed"
                            live_tab_ready = True
                        else:
                            auth_outcome = "blocked" if self.blockers else st
                            if not self.blockers:
                                self._add_blocker(
                                    f"auth_{st}",
                                    f"Automated Blackbox login did not complete ({st}) for {self.origin}.",
                                )

                    final_auth_state = str((self._inspect(driver).get("auth_state") or {}).get("state", "unknown"))

                elif mode == "explore":
                    driver.goto(self.normalized_url)
                    snap = self._inspect(driver)
                    initial_auth_state = str((snap.get("auth_state") or {}).get("state", "unknown"))
                    explore_stats = self._explore_phase(driver)
                    final_auth_state = str((self._inspect(driver).get("auth_state") or {}).get("state", "unknown"))
                    live_tab_ready = True

                else:  # full
                    blueprint = self._discover_phase(driver)
                    initial_auth_state = str(blueprint.get("initial_auth_state") or "unknown")

                    if not self.blockers:
                        no_auth_discovered = (
                            initial_auth_state != "authenticated"
                            and not (blueprint.get("login_field_roles") or [])
                            and not (blueprint.get("signup_field_roles") or [])
                            and not (blueprint.get("oauth_providers") or [])
                        )
                        if no_auth_discovered and not self.config.signup_new:
                            self._record_step(
                                "auth",
                                "detect_auth_requirement",
                                "skipped",
                                "No login/signup surface discovered on live URL; running guest black-box exploration.",
                                url=self.normalized_url,
                            )
                            auth_outcome = "public_no_auth_needed"
                            explore_stats = self._explore_phase(driver)
                            live_tab_ready = True
                        else:
                            if self.config.signup_new:
                                sres = self._signup_phase(driver)
                                active_account = sres.get("account")
                                if sres.get("status") == "created_needs_login" and active_account:
                                    auth_res = self._login_phase(driver, explicit_account=active_account, allow_auto_register=False)
                                else:
                                    auth_res = sres
                            else:
                                auth_res = self._login_phase(driver, allow_auto_register=self.config.auto_register)
                                active_account = auth_res.get("account")

                            auth_outcome = str(auth_res.get("status") or "")
                            if auth_res.get("status") in ("authenticated", "reused_session"):
                                onboarding_res = self._onboarding_phase(driver, active_account)
                                if not self.blockers:
                                    reload_persisted = self._reload_persistence_check(driver)
                                    final_url = self._refresh_post_auth_blueprint(driver, blueprint)
                                    live_tab_ready = True
                                    explore_stats = self._explore_phase(driver)
                                    if self.config.verify_roundtrip:
                                        roundtrip_ok = self._logout_and_relogin_roundtrip(driver, active_account)
                            elif auth_res.get("status") in ("no_login_form", "no_signup_form"):
                                explore_stats = self._explore_phase(driver)

                    final_auth_state = str((self._inspect(driver).get("auth_state") or {}).get("state", "unknown"))

                telemetry_export = driver.telemetry.export()
        except Exception as exc:
            fatal_error = redact_text(str(exc), self._secrets_to_redact)
            self._record_step("engine", "fatal_error", "fail", fatal_error)

        duration = round(time.monotonic() - t0, 2)
        console_err_count = len(telemetry_export.get("console_errors") or [])
        page_exc_count = len(telemetry_export.get("page_exceptions") or [])
        net_err_count = len(telemetry_export.get("network_errors") or [])
        has_fail = bool(fatal_error) or any(s.status == "fail" for s in self.steps)
        has_blocked = bool(self.blockers) or any(s.status == "blocked" for s in self.steps)
        has_warn = any(s.status == "warn" for s in self.steps) or console_err_count > 0 or page_exc_count > 0

        if has_fail:
            verdict = "FAIL"
        elif has_blocked:
            verdict = "BLOCKED"
        elif has_warn:
            verdict = "WARN"
        else:
            verdict = "PASS"

        authenticated_ok = bool(
            final_auth_state == "authenticated"
            or auth_outcome in ("authenticated", "reused_session")
        )
        report: dict[str, Any] = {
            "run_id": self.run_id,
            "verdict": verdict,
            "mode": self.config.mode,
            "target_url": self.normalized_url,
            "origin": self.origin,
            "site_slug": self.site_slug,
            "chrome_profile": self.profile,
            "fresh_context": effective_fresh_context,
            "blackbox_boundary": {
                "url_only_input": True,
                "project_files_accessed": 0,
            },
            "started_at": started_at,
            "finished_at": utc_now_iso(),
            "duration_seconds": duration,
            "summary": {
                "initial_auth_state": initial_auth_state,
                "final_auth_state": final_auth_state,
                "auth_outcome": auth_outcome or ("authenticated" if authenticated_ok else "unknown"),
                "authenticated": authenticated_ok,
                "live_tab_ready": live_tab_ready,
                "final_url": final_url or str(onboarding_res.get("final_url") or (blueprint or {}).get("post_auth_url") or (blueprint or {}).get("landing_url") or self.normalized_url),
                "onboarding_status": onboarding_res.get("status", "not_needed"),
                "onboarding_steps_completed": int(onboarding_res.get("steps_completed") or 0),
                "account_email": (active_account or {}).get("email"),
                "reload_persisted": reload_persisted,
                "pages_explored": explore_stats.get("pages_explored", 0),
                "actions_executed": explore_stats.get("actions_executed", 0),
                "roundtrip_verified": roundtrip_ok,
                "console_errors": console_err_count,
                "page_exceptions": page_exc_count,
                "network_errors": net_err_count,
            },
            "blockers": self.blockers,
            "steps": [s.to_dict() for s in self.steps],
            "blueprint": blueprint,
            "screenshots": self.screenshots,
            "telemetry": telemetry_export,
        }

        artifact_paths = save_run_artifacts(
            self.run_dir,
            report,
            blueprint=blueprint,
            secret_values=self._secrets_to_redact,
        )
        report["artifacts"] = artifact_paths
        return report
