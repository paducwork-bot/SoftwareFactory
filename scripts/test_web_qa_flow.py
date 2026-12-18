#!/usr/bin/env python3
"""
Unit & End-to-End State-Machine Tests for SoftwareFactory Black-Box Chrome Web QA Flow.
Covers:
  - Strict URL-only validation & zero-`projects/` boundary guard
  - Synthetic account generation & plus-addressing
  - 0600 local AccountVault persistence & secret redaction
  - Live DOM inspector JS syntax validation (`node --check`)
  - TelemetryRecorder (console errors, JS exceptions, HTTP >=400, stream-safe inflight tracking)
  - Full black-box flow (2-hop modal discovery -> signup -> login -> F5 reload -> explore -> roundtrip)
  - CAPTCHA / Email Verification / OAuth-only graceful BLOCKED gates (never bypasses)
  - Declarative black-box scenario steps (`assert_text`, `assert_url_contains`, `assert_no_errors`)
  - CLI parsing & shell integration syntax
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SF_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SF_ROOT / "shared" / "libs" / "web-qa"))
sys.path.insert(0, str(SF_ROOT / "scripts"))

import web_qa_flow  # noqa: E402
from web_qa import (  # noqa: E402
    AccountVault,
    BlackBoxBoundaryError,
    BlackBoxWebQAFlow,
    CHROME_GMAIL_CLICK_FIRST_ROW_JS,
    CHROME_GMAIL_READ_OPEN_MESSAGE_JS,
    CHROME_GMAIL_SEARCH_EXTRACT_JS,
    FlowConfig,
    INSPECT_CHROME_GMAIL_SESSION_JS,
    INSPECT_GOOGLE_AUTH_JS,
    INSPECT_PAGE_JS,
    TelemetryRecorder,
    VerificationArtifact,
    ensure_non_project_path,
    extract_verification_from_email,
    generate_synthetic_account,
    redact_secrets_in_obj,
    sanitize_url_for_log,
    validate_target_url,
)
from web_qa.mail_verifier import _poll_gmail_cli_once  # noqa: E402
from web_qa.dom_inspector import (  # noqa: E402
    build_clear_input_js,
    build_element_center_js,
    build_find_text_selector_js,
    build_set_checkbox_js,
    build_set_input_value_js,
    build_verify_input_value_js,
)


class _FakeWebAppDriver:
    """Deterministic in-memory SPA website simulator implementing the ChromeTabDriver interface."""

    def __init__(
        self,
        *,
        origin: str = "https://demo-app.example.com",
        captcha_on_signup: bool = False,
        require_email_verify: bool = False,
        oauth_only: bool = False,
        initial_logged_in: bool = False,
        signup_redirects_to_login: bool = False,
    ) -> None:
        self.origin = origin.rstrip("/")
        self.captcha_on_signup = captcha_on_signup
        self.require_email_verify = require_email_verify
        self.oauth_only = oauth_only
        self.signup_redirects_to_login = signup_redirects_to_login

        self.telemetry = TelemetryRecorder()
        self.url = f"{self.origin}/"
        self.modal: str | None = None  # None | "login" | "signup" | "verify"
        self.logged_in = initial_logged_in
        self.cookies: set[str] = {"session_id"} if initial_logged_in else set()
        self.registered_users: dict[str, str] = {}  # email -> password
        self.inputs: dict[str, Any] = {}
        self.active_tab = "Overview"
        self.account_menu_open = False
        self.alerts: list[str] = []
        self.shots: list[str] = []

    def __enter__(self) -> "_FakeWebAppDriver":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        pass

    def wait_settled(self, *, idle_ms: int = 900, max_wait: float = 8.0) -> None:
        pass

    def goto(self, url: str, **kwargs: Any) -> dict[str, Any]:
        self.url = url
        self.modal = None
        self.alerts = []
        self.account_menu_open = False
        return {"frameId": "main"}

    def reload(self, **kwargs: Any) -> None:
        # Session persists iff session_id cookie exists
        self.logged_in = "session_id" in self.cookies
        self.modal = None
        self.account_menu_open = False

    def get_cookie_names(self) -> list[str]:
        return sorted(self.cookies)

    def screenshot(self, path: Path) -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")
        self.shots.append(str(path))
        return str(path)

    def press_key(self, key_name: str) -> None:
        if key_name == "Enter" and self.modal in ("login", "signup"):
            self._handle_submit()

    def set_checkbox(self, selector: str, checked: bool = True) -> dict[str, Any]:
        self.inputs[selector] = bool(checked)
        return {"ok": True, "checked": bool(checked)}

    def fill_selector(self, selector: str, value: str) -> dict[str, Any]:
        self.inputs[selector] = value
        return {"ok": True, "selector": selector}

    def click_text(self, text: str, *, exact: bool = False) -> dict[str, Any]:
        if text.lower() in ("markets", "charts"):
            self.active_tab = text
            return {"ok": True, "text": text}
        return {"ok": False, "text": text}

    def click_selector(self, selector: str) -> dict[str, Any]:
        self.alerts = []
        if selector == "#btn-open-signin":
            self.modal = "login"
            return {"ok": True}
        if selector == "#tab-switch-signup":
            self.modal = "signup"
            return {"ok": True}
        if selector == "#tab-switch-login":
            self.modal = "login"
            return {"ok": True}
        if selector == "#btn-submit-signup" or selector == "#btn-submit-login":
            self._handle_submit()
            return {"ok": True}
        if selector == "#btn-account-menu":
            self.account_menu_open = True
            return {"ok": True}
        if selector == "#btn-logout":
            self.logged_in = False
            self.cookies.discard("session_id")
            self.account_menu_open = False
            self.url = f"{self.origin}/"
            return {"ok": True}
        if selector.startswith("#tab-"):
            self.active_tab = selector.replace("#tab-", "")
            return {"ok": True}
        return {"ok": False, "reason": "unknown_selector"}

    def _handle_submit(self) -> None:
        if self.modal == "signup":
            email = str(self.inputs.get("#signup-email") or "")
            pwd = str(self.inputs.get("#signup-password") or "")
            cpwd = str(self.inputs.get("#signup-confirm") or "")
            terms = bool(self.inputs.get("#signup-terms"))
            if not email or not pwd or pwd != cpwd or not terms:
                self.alerts = ["Invalid registration details or terms not accepted"]
                self.telemetry.on_cdp_event("Network.requestWillBeSent", {"requestId": "r1", "type": "Fetch", "request": {"method": "POST", "url": f"{self.origin}/api/auth/register"}})
                self.telemetry.on_cdp_event("Network.responseReceived", {"requestId": "r1", "type": "Fetch", "response": {"status": 422, "url": f"{self.origin}/api/auth/register", "mimeType": "application/json"}})
                return
            self.registered_users[email] = pwd
            self.telemetry.on_cdp_event("Network.requestWillBeSent", {"requestId": "r2", "type": "Fetch", "request": {"method": "POST", "url": f"{self.origin}/api/auth/register"}})
            self.telemetry.on_cdp_event("Network.responseReceived", {"requestId": "r2", "type": "Fetch", "response": {"status": 201, "url": f"{self.origin}/api/auth/register", "mimeType": "application/json"}})
            if self.require_email_verify:
                self.modal = "verify"
                return
            if self.signup_redirects_to_login:
                self.modal = "login"
                self.alerts = ["Account created! Please sign in."]
                return
            self.logged_in = True
            self.cookies.add("session_id")
            self.modal = None
            self.url = f"{self.origin}/dashboard"

        elif self.modal == "login":
            email = str(self.inputs.get("#login-email") or "")
            pwd = str(self.inputs.get("#login-password") or "")
            if self.registered_users.get(email) == pwd and email:
                self.telemetry.on_cdp_event("Network.requestWillBeSent", {"requestId": "r3", "type": "Fetch", "request": {"method": "POST", "url": f"{self.origin}/api/auth/login"}})
                self.telemetry.on_cdp_event("Network.responseReceived", {"requestId": "r3", "type": "Fetch", "response": {"status": 200, "url": f"{self.origin}/api/auth/login", "mimeType": "application/json"}})
                self.logged_in = True
                self.cookies.add("session_id")
                self.modal = None
                self.url = f"{self.origin}/dashboard"
            else:
                self.alerts = ["Invalid email or password"]
                self.telemetry.on_cdp_event("Network.requestWillBeSent", {"requestId": "r4", "type": "Fetch", "request": {"method": "POST", "url": f"{self.origin}/api/auth/login"}})
                self.telemetry.on_cdp_event("Network.responseReceived", {"requestId": "r4", "type": "Fetch", "response": {"status": 401, "url": f"{self.origin}/api/auth/login", "mimeType": "application/json"}})

    def inspect_page(self) -> dict[str, Any]:
        parsed = urlparse(self.url)
        triggers: dict[str, list[dict[str, Any]]] = {
            "login": [],
            "signup": [],
            "logout": [],
            "oauth": [],
            "account_menu": [],
        }
        forms: list[dict[str, Any]] = []
        captcha_providers: list[str] = []
        email_verify_hints: list[str] = []

        if self.logged_in:
            triggers["account_menu"] = [{"selector": "#btn-account-menu", "text": "Account", "aria_label": "Account", "tag": "button", "score": 50}]
            if self.account_menu_open:
                triggers["logout"] = [{"selector": "#btn-logout", "text": "Đăng xuất", "aria_label": "", "tag": "button", "score": 60}]
        else:
            # 2-hop UX: Navbar ONLY shows Sign In; Sign Up lives inside the modal!
            triggers["login"] = [{"selector": "#btn-open-signin", "text": "Sign In", "href": "", "tag": "button", "in_modal": False, "in_header": True, "score": 95}]

        if self.modal == "login":
            if self.oauth_only:
                triggers["oauth"] = [{"selector": "#btn-oauth-google", "text": "Continue with Google", "provider": "google", "tag": "button", "in_modal": True}]
            else:
                forms.append({
                    "form_kind": "login",
                    "in_modal": True,
                    "heading": "Sign In",
                    "field_roles": ["email", "password"],
                    "fields": [
                        {"selector": "#login-email", "role": "email", "input_type": "email", "disabled": False},
                        {"selector": "#login-password", "role": "password", "input_type": "password", "disabled": False},
                    ],
                    "submit_button": {"selector": "#btn-submit-login", "text": "Sign In", "disabled": False},
                    "mode_switch_triggers": [
                        {"selector": "#tab-switch-signup", "text": "Create Account", "target_mode": "signup"},
                    ],
                })
        elif self.modal == "signup":
            if self.captcha_on_signup:
                captcha_providers.append("cloudflare_turnstile")
            forms.append({
                "form_kind": "signup",
                "in_modal": True,
                "heading": "Create Account",
                "field_roles": ["display_name", "email", "password", "confirm_password", "terms_checkbox"],
                "fields": [
                    {"selector": "#signup-name", "role": "display_name", "input_type": "text", "disabled": False},
                    {"selector": "#signup-email", "role": "email", "input_type": "email", "disabled": False},
                    {"selector": "#signup-password", "role": "password", "input_type": "password", "disabled": False},
                    {"selector": "#signup-confirm", "role": "confirm_password", "input_type": "password", "disabled": False},
                    {"selector": "#signup-terms", "role": "terms_checkbox", "input_type": "checkbox", "disabled": False},
                ],
                "submit_button": {"selector": "#btn-submit-signup", "text": "Create Account", "disabled": False},
                "mode_switch_triggers": [
                    {"selector": "#tab-switch-login", "text": "Sign In", "target_mode": "login"},
                ],
            })
        elif self.modal == "verify":
            email_verify_hints.append("Please check your inbox and verify your email address.")

        auth_state = "authenticated" if self.logged_in else "unauthenticated"
        return {
            "url": self.url,
            "origin": self.origin,
            "pathname": parsed.path or "/",
            "title": f"Demo Trade Terminal - {self.active_tab}",
            "lang": "en",
            "ready_state": "complete",
            "has_open_modal": self.modal is not None,
            "visible_text_len": 400,
            "body_text_sample": f"Demo Trade Terminal {self.active_tab} {'Dashboard Workspace' if self.logged_in else 'Welcome Sign In'}",
            "headings": ["Demo Trade Terminal"],
            "error_overlay": {"detected": False, "reasons": []},
            "gates": {
                "captcha_detected": bool(captcha_providers),
                "captcha_providers": captcha_providers,
                "email_verification_detected": bool(email_verify_hints),
                "email_verification_hints": email_verify_hints,
                "oauth_only_detected": self.oauth_only and self.modal == "login",
            },
            "auth_state": {
                "state": auth_state,
                "confidence": 0.92,
                "authenticated_signals": ["account_menu:Account"] if self.logged_in else [],
                "unauthenticated_signals": [] if self.logged_in else ["login_trigger:Sign In"],
                "local_storage_auth_keys": ["auth_user"] if self.logged_in else [],
                "session_storage_auth_keys": [],
            },
            "triggers": triggers,
            "forms": forms,
            "alerts": list(self.alerts),
            "explore_targets": {
                "nav_links": [
                    {"url": f"{self.origin}/markets", "pathname": "/markets", "text": "Markets", "selector": "a[href='/markets']", "in_nav": True},
                    {"url": f"{self.origin}/watchlist", "pathname": "/watchlist", "text": "Watchlist", "selector": "a[href='/watchlist']", "in_nav": True},
                ] if self.logged_in else [],
                "tabs": [
                    {"selector": "#tab-Overview", "text": "Overview", "selected": self.active_tab == "Overview", "in_modal": False},
                    {"selector": "#tab-Markets", "text": "Markets", "selected": self.active_tab == "Markets", "in_modal": False},
                ],
                "search_inputs": [
                    {"selector": "#search-symbol", "placeholder": "Search symbol...", "label": "Search"},
                ] if self.logged_in else [],
                "safe_buttons": [],
            },
        }


class ChromeDriverLifecycleTests(unittest.TestCase):
    def setUp(self):
        from web_qa import cdp_driver
        self.mod = cdp_driver
        self.session = self.enterContext(mock.patch.object(cdp_driver, "ManagedChromeSession")).return_value
        self.session.owned = False
        self.session.acquire_task_target.return_value = {"target_id": "t", "window_id": 5}
        self.rpc = self.enterContext(mock.patch.object(cdp_driver.cp, "cdp_call"))
        self.page = self.enterContext(mock.patch.object(cdp_driver, "CDPSession"))
        self.lookup = self.enterContext(mock.patch.object(cdp_driver.ChromeTabDriver, "_find_page_ws_url"))

    def test_attaching_leaves_user_window_size_unchanged(self):
        with self.mod.ChromeTabDriver(viewport=(400, 800)):
            pass
        self.assertNotIn("Browser.setWindowBounds", [call.args[1] for call in self.rpc.call_args_list])
        self.assertIn("Emulation.setDeviceMetricsOverride", [call.args[0] for call in self.page.return_value.call.call_args_list])
        self.session.__exit__.assert_called_once()

    def test_failed_setup_disposes_private_context_despite_keep_open(self):
        self.rpc.return_value = {"browserContextId": "fixture"}
        self.lookup.side_effect = RuntimeError("closed target")
        with self.assertRaisesRegex(RuntimeError, "closed target"):
            with self.mod.ChromeTabDriver(fresh_context=True, keep_open=True):
                self.fail()
        calls = [call.args[1] for call in self.rpc.call_args_list]
        self.assertIn("Target.closeTarget", calls)
        self.assertIn("Target.disposeBrowserContext", calls)
        self.session.__exit__.assert_called_once()
        self.session.mark_window_reusable_on_exit.assert_not_called()

    def test_release_failure_is_visible_to_caller(self):
        self.session.__exit__.side_effect = RuntimeError("shutdown incomplete")
        with self.assertRaisesRegex(RuntimeError, "shutdown incomplete"):
            with self.mod.ChromeTabDriver():
                pass


class BlackBoxBoundaryAndVaultTests(unittest.TestCase):
    def test_validate_target_url_accepts_http_https_and_rejects_project_paths(self):
        norm, origin, slug = validate_target_url("https://trade.mexxai.com/")
        self.assertEqual(norm, "https://trade.mexxai.com/")
        self.assertEqual(origin, "https://trade.mexxai.com")
        self.assertEqual(slug, "trade-mexxai-com")

        norm2, origin2, slug2 = validate_target_url("localhost:3000/app")
        self.assertEqual(norm2, "http://localhost:3000/app")
        self.assertEqual(origin2, "http://localhost:3000")
        self.assertEqual(slug2, "localhost-3000")

        for bad in (
            "",
            "projects/products/onlydict",
            "/Volumes/WD_BLACK/Documents/SoftwareFactory/projects/products/bottradeforex-clone",
            "./projects/learning/language-extension",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "chrome://settings",
            "https://user:pass@trade.mexxai.com/",
        ):
            with self.assertRaises(BlackBoxBoundaryError, msg=f"Should reject {bad!r}"):
                validate_target_url(bad)

    def test_ensure_non_project_path_blocks_projects_directory(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "projects" / "products" / "demo").mkdir(parents=True)
            with self.assertRaises(BlackBoxBoundaryError):
                ensure_non_project_path(root / "projects" / "products" / "demo" / "out", root)
            safe = ensure_non_project_path(root / "assessments" / "web-qa", root)
            self.assertEqual(safe, (root / "assessments" / "web-qa").resolve())

    def test_synthetic_account_and_vault_0600_and_redaction(self):
        acct1 = generate_synthetic_account("https://trade.mexxai.com")
        self.assertTrue(acct1["email"].endswith("@example.com"))
        self.assertGreaterEqual(len(acct1["password"]), 12)
        self.assertTrue(acct1["password"].startswith("SfQa!"))

        acct2 = generate_synthetic_account("https://trade.mexxai.com", email_base="tester@gmail.com")
        self.assertTrue(acct2["email"].startswith("tester+sfqa-"))
        self.assertTrue(acct2["email"].endswith("@gmail.com"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vault = AccountVault(sf_root=root)
            saved_sanitized = vault.save_account("https://trade.mexxai.com", acct1)
            self.assertEqual(saved_sanitized["password"], "<REDACTED>")
            mode = stat.S_IMODE(vault.path.stat().st_mode)
            self.assertEqual(mode, 0o600)

            latest = vault.get_latest_account("https://trade.mexxai.com", include_secrets=True)
            self.assertIsNotNone(latest)
            self.assertEqual(latest["password"], acct1["password"])

            listed = vault.list_accounts("https://trade.mexxai.com", include_secrets=False)
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["password"], "<REDACTED>")

            redacted = redact_secrets_in_obj(
                {"detail": f"pwd was {acct1['password']} and Bearer abc123xyz", "password": acct1["password"]},
                [acct1["password"]],
            )
            self.assertNotIn(acct1["password"], json.dumps(redacted))
            self.assertEqual(redacted["password"], "<REDACTED>")

    def test_sanitize_url_for_log_strips_sensitive_query_params(self):
        cleaned = sanitize_url_for_log("https://trade.mexxai.com/callback?token=supersecret&tab=markets&code=999999")
        self.assertNotIn("supersecret", cleaned)
        self.assertNotIn("999999", cleaned)
        self.assertIn("tab=markets", cleaned)

    def test_dom_inspector_js_syntax_valid_in_node(self):
        snippets = [
            INSPECT_PAGE_JS,
            INSPECT_GOOGLE_AUTH_JS,
            INSPECT_CHROME_GMAIL_SESSION_JS,
            CHROME_GMAIL_SEARCH_EXTRACT_JS,
            CHROME_GMAIL_CLICK_FIRST_ROW_JS,
            CHROME_GMAIL_READ_OPEN_MESSAGE_JS,
            build_find_text_selector_js("Sign In"),
            build_element_center_js("#btn"),
            build_set_input_value_js("#email", "a@b.com"),
            build_clear_input_js("#email"),
            build_verify_input_value_js("#email", "a@b.com"),
            build_set_checkbox_js("#terms", True),
        ]
        with tempfile.TemporaryDirectory() as td:
            for idx, js in enumerate(snippets):
                f = Path(td) / f"snippet_{idx}.js"
                f.write_text(f"const __result = {js};\n", encoding="utf-8")
                res = subprocess.run(["node", "--check", str(f)], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, f"JS syntax error in snippet {idx}: {res.stderr}")

    def test_telemetry_recorder_ignores_streaming_in_inflight(self):
        rec = TelemetryRecorder()
        rec.on_cdp_event("Network.requestWillBeSent", {"requestId": "ws1", "type": "WebSocket", "request": {"method": "GET", "url": "https://trade.mexxai.com/ws"}})
        rec.on_cdp_event("Network.requestWillBeSent", {"requestId": "sse1", "type": "EventSource", "request": {"method": "GET", "url": "https://trade.mexxai.com/events"}})
        self.assertEqual(rec.inflight_count(), 0)
        rec.on_cdp_event("Network.requestWillBeSent", {"requestId": "api1", "type": "Fetch", "request": {"method": "POST", "url": "https://trade.mexxai.com/api/auth?token=abc"}})
        self.assertEqual(rec.inflight_count(), 1)
        rec.on_cdp_event("Network.responseReceived", {"requestId": "api1", "type": "Fetch", "response": {"status": 500, "statusText": "Err", "url": "https://trade.mexxai.com/api/auth?token=abc", "mimeType": "application/json"}})
        self.assertEqual(rec.inflight_count(), 0)
        exp = rec.export()
        self.assertEqual(len(exp["network_errors"]), 1)
        self.assertNotIn("token=abc", exp["network_errors"][0]["url"])


class BlackBoxFlowOrchestrationTests(unittest.TestCase):
    def _make_temp_sf_root(self, td: str) -> Path:
        root = Path(td)
        (root / "scripts").mkdir(parents=True, exist_ok=True)
        (root / "shared" / "credentials").mkdir(parents=True, exist_ok=True)
        (root / "assessments").mkdir(parents=True, exist_ok=True)
        (root / "factory.yaml").write_text(
            "shared:\n  chrome_profiles:\n    default_profile: web-qa\n    profiles:\n      web-qa:\n        scope: dedicated\n        debug_port: 9226\n",
            encoding="utf-8",
        )
        return root

    def test_full_end_to_end_2hop_discover_signup_reload_explore_and_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._make_temp_sf_root(td)
            fake_driver = _FakeWebAppDriver(signup_redirects_to_login=True)

            cfg = FlowConfig(
                target_url="https://demo-app.example.com/",
                mode="full",
                verify_roundtrip=True,
                pacing_scale=0.0,
                sf_root=root,
            )
            flow = BlackBoxWebQAFlow(cfg, driver_factory=lambda **kw: fake_driver, sleep_fn=lambda _: None)
            report = flow.execute()

            self.assertEqual(report["verdict"], "PASS", json.dumps(report["steps"], indent=2))
            self.assertEqual(report["blackbox_boundary"]["project_files_accessed"], 0)
            self.assertTrue(report["blueprint"]["login_form_in_modal"])
            self.assertTrue(report["blueprint"]["signup_form_in_modal"])
            self.assertIn("confirm_password", report["blueprint"]["signup_field_roles"])
            self.assertEqual(report["summary"]["initial_auth_state"], "unauthenticated")
            self.assertEqual(report["summary"]["final_auth_state"], "authenticated")
            self.assertTrue(report["summary"]["reload_persisted"])
            self.assertTrue(report["summary"]["roundtrip_verified"])
            self.assertGreaterEqual(report["summary"]["pages_explored"], 2)
            self.assertGreaterEqual(report["summary"]["actions_executed"], 2)

            # Verify account saved to 0600 vault & redacted in report.json / report.md
            vault = AccountVault(sf_root=root)
            saved = vault.get_latest_account("https://demo-app.example.com", include_secrets=True)
            self.assertIsNotNone(saved)
            report_md = Path(report["artifacts"]["report_md"]).read_text(encoding="utf-8")
            report_json = Path(report["artifacts"]["report_json"]).read_text(encoding="utf-8")
            self.assertNotIn(saved["password"], report_md)
            self.assertNotIn(saved["password"], report_json)

    def test_resolve_default_qa_profile_honors_factory_default_profile(self):
        from web_qa.cdp_driver import resolve_default_qa_profile

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "factory.yaml").write_text(
                "shared:\n"
                "  chrome_profiles:\n"
                "    default_profile: feedcontrolbot\n"
                "    profiles:\n"
                "      feedcontrolbot:\n"
                "        scope: shared\n"
                "        debug_port: 9222\n"
                "      web-qa:\n"
                "        scope: dedicated\n"
                "        debug_port: 9226\n",
                encoding="utf-8",
            )
            self.assertEqual(resolve_default_qa_profile(root), "feedcontrolbot")
            self.assertEqual(resolve_default_qa_profile(root, "web-qa"), "web-qa")

    def test_captcha_gate_stops_cleanly_as_blocked_never_bypasses(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._make_temp_sf_root(td)
            fake_driver = _FakeWebAppDriver(captcha_on_signup=True)
            cfg = FlowConfig(
                target_url="https://demo-app.example.com/",
                mode="signup",
                pacing_scale=0.0,
                sf_root=root,
            )
            flow = BlackBoxWebQAFlow(cfg, driver_factory=lambda **kw: fake_driver, sleep_fn=lambda _: None)
            report = flow.execute()
            self.assertEqual(report["verdict"], "BLOCKED")
            self.assertTrue(any("captcha" in b["code"] for b in report["blockers"]))
            # Must NOT have created or submitted the account
            self.assertEqual(len(fake_driver.registered_users), 0)

    def test_email_verification_gate_reports_blocked_and_saves_pending_account(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._make_temp_sf_root(td)
            fake_driver = _FakeWebAppDriver(require_email_verify=True)
            cfg = FlowConfig(
                target_url="https://demo-app.example.com/",
                mode="signup",
                mail_source="none",
                pacing_scale=0.0,
                sf_root=root,
            )
            flow = BlackBoxWebQAFlow(cfg, driver_factory=lambda **kw: fake_driver, sleep_fn=lambda _: None)
            report = flow.execute()
            self.assertEqual(report["verdict"], "BLOCKED")
            self.assertTrue(any(b["code"] == "needs_email_verification" for b in report["blockers"]))
            saved = AccountVault(sf_root=root).get_latest_account("https://demo-app.example.com", include_secrets=False)
            self.assertIsNotNone(saved)
            self.assertEqual(saved["status"], "pending_verification")

    def test_oauth_only_site_reports_blocked_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._make_temp_sf_root(td)
            fake_driver = _FakeWebAppDriver(oauth_only=True)
            cfg = FlowConfig(
                target_url="https://demo-app.example.com/",
                mode="login",
                auth_provider="email",
                email="a@example.com",
                password="StrongPassword123!",
                pacing_scale=0.0,
                sf_root=root,
            )
            flow = BlackBoxWebQAFlow(cfg, driver_factory=lambda **kw: fake_driver, sleep_fn=lambda _: None)
            report = flow.execute()
            self.assertEqual(report["verdict"], "BLOCKED")
            self.assertTrue(any(b["code"] == "oauth_only" for b in report["blockers"]))

    def test_session_reuse_and_declarative_blackbox_scenario(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._make_temp_sf_root(td)
            scenario_file = root / "scenario.json"
            scenario_file.write_text(
                json.dumps({
                    "steps": [
                        {"action": "click_text", "text": "Markets"},
                        {"action": "assert_text", "text": "Markets"},
                        {"action": "assert_url_contains", "value": "demo-app.example.com"},
                        {"action": "assert_no_errors"},
                        {"action": "screenshot", "label": "markets_ok"},
                    ]
                }),
                encoding="utf-8",
            )
            fake_driver = _FakeWebAppDriver(initial_logged_in=True)
            cfg = FlowConfig(
                target_url="https://demo-app.example.com/",
                mode="full",
                scenario_path=str(scenario_file),
                max_pages=1,
                pacing_scale=0.0,
                sf_root=root,
            )
            flow = BlackBoxWebQAFlow(cfg, driver_factory=lambda **kw: fake_driver, sleep_fn=lambda _: None)
            report = flow.execute()
            self.assertEqual(report["verdict"], "PASS", json.dumps(report["steps"], indent=2))
            self.assertTrue(any(s["action"] == "check_existing_session" for s in report["steps"]))
            self.assertTrue(any(s["action"] == "step_4_assert_no_errors" and s["status"] == "ok" for s in report["steps"]))

    def test_cli_rejects_project_path_with_exit_2(self):
        rc = web_qa_flow.main(["discover", "projects/products/onlydict", "--json"])
        self.assertEqual(rc, 2)


class _FakeMailFetcher:
    def __init__(self, *, email_base: str = "paduc.work@gmail.com", artifact: VerificationArtifact | None = None):
        self.email_base = email_base
        self.artifact = artifact or VerificationArtifact(found=False, error="not found")
        self.last_recipient = ""

    def resolve_default_email_base(self) -> str:
        return self.email_base

    def wait_for_verification_email(self, *, recipient_email: str, **kwargs: Any) -> VerificationArtifact:
        self.last_recipient = recipient_email
        return self.artifact


class _FakeGooglePopupTab:
    def __init__(self, parent: "_FakeGmailAndOtpDriver", *, signed_in: bool = True) -> None:
        self.parent = parent
        self.signed_in = signed_in
        self.stage = "account_chooser" if signed_in else "email_signin_required"

    def __enter__(self) -> "_FakeGooglePopupTab":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        pass

    def wait_ready(self, timeout: float = 10.0) -> None:
        pass

    def eval_js(self, expr: str) -> dict[str, Any]:
        if self.stage == "done":
            raise RuntimeError("Popup closed")
        if self.stage == "account_chooser":
            return {
                "on_google": True,
                "url": "https://accounts.google.com/o/oauth2/auth",
                "screen": "account_chooser",
                "accounts": [
                    {"email": "paduc.work@gmail.com", "signed_out": False, "x": 150, "y": 220},
                ],
                "consent_buttons": [],
            }
        if self.stage == "consent_screen":
            return {
                "on_google": True,
                "url": "https://accounts.google.com/signin/oauth/consent",
                "screen": "consent_screen",
                "accounts": [],
                "consent_buttons": [{"text": "Continue", "is_approve_id": True, "x": 200, "y": 400}],
            }
        return {
            "on_google": True,
            "url": "https://accounts.google.com/v3/signin",
            "screen": "email_signin_required",
            "accounts": [],
            "consent_buttons": [],
        }

    def click_at(self, x: float, y: float) -> None:
        if self.stage == "account_chooser":
            self.stage = "consent_screen"
        elif self.stage == "consent_screen":
            self.stage = "done"
            self.parent.logged_in = True
            self.parent.cookies.add("session_id")
            self.parent.modal = None
            self.parent.popup_open = False
            self.parent.url = f"{self.parent.origin}/dashboard"


class _FakeGmailAndOtpDriver(_FakeWebAppDriver):
    """Extends fake SPA with split 6-box OTP, activation link, and Google OAuth popup."""

    def __init__(
        self,
        *,
        expected_otp: str = "849201",
        verify_mode: str = "split_otp",  # split_otp | link
        google_signed_in: bool = True,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.expected_otp = expected_otp
        self.verify_mode = verify_mode
        self.google_signed_in = google_signed_in
        self.popup_open = False
        self.otp_digits: dict[str, str] = {}

    def get_current_url(self) -> str:
        return self.url

    def list_targets(self) -> list[dict[str, Any]]:
        targets = [{"id": "main-tab", "type": "page", "url": self.url}]
        if self.popup_open:
            targets.append({"id": "google-popup-1", "type": "page", "url": "https://accounts.google.com/o/oauth2/auth"})
        return targets

    def attach_existing_target(self, target_id: str) -> _FakeGooglePopupTab:
        return _FakeGooglePopupTab(self, signed_in=self.google_signed_in)

    def bring_to_front(self) -> None:
        pass

    def goto(self, url: str, **kwargs: Any) -> dict[str, Any]:
        if "/verify?token=good-token" in url:
            self.logged_in = True
            self.cookies.add("session_id")
            self.modal = None
            self.url = f"{self.origin}/dashboard"
            return {"frameId": "main"}
        return super().goto(url, **kwargs)

    def click_selector(self, selector: str) -> dict[str, Any]:
        if selector == "#btn-oauth-google":
            self.popup_open = True
            return {"ok": True}
        if selector == "#btn-verify-otp":
            code = "".join(self.otp_digits.get(f"#otp-{i}", "") for i in range(6))
            if code == self.expected_otp:
                self.logged_in = True
                self.cookies.add("session_id")
                self.modal = None
                self.url = f"{self.origin}/dashboard"
            else:
                self.alerts = ["Invalid verification code"]
            return {"ok": True}
        return super().click_selector(selector)

    def fill_selector(self, selector: str, value: str) -> dict[str, Any]:
        if selector.startswith("#otp-"):
            self.otp_digits[selector] = value
            return {"ok": True, "selector": selector}
        return super().fill_selector(selector, value)

    def inspect_page(self) -> dict[str, Any]:
        snap = super().inspect_page()
        if self.modal == "verify" and self.verify_mode == "split_otp":
            snap["forms"] = [{
                "form_kind": "otp",
                "is_split_otp": True,
                "in_modal": True,
                "heading": "Enter 6-digit verification code",
                "field_roles": ["otp_digit"],
                "fields": [
                    {"selector": f"#otp-{i}", "role": "otp_digit", "otp_index": i, "input_type": "text", "disabled": False}
                    for i in range(6)
                ],
                "submit_button": {"selector": "#btn-verify-otp", "text": "Verify", "disabled": False},
                "mode_switch_triggers": [],
            }]
        return snap


class _FakeOnboardingDriver(_FakeWebAppDriver):
    """Multi-step SaaS onboarding wizard mock (workspace -> role/cards -> invite skip -> plan/paywall -> dashboard)."""

    def __init__(self, *, hard_paywall: bool = False, captcha_on_ob: bool = False) -> None:
        super().__init__(origin="https://saas-onboard.example.com", initial_logged_in=True)
        self.hard_paywall = hard_paywall
        self.captcha_on_ob = captcha_on_ob
        self.ob_step = 1  # 1: workspace form, 2: role/cards+radio, 3: invite skip, 4: plan/paywall, 5: dashboard
        self.url = f"{self.origin}/onboarding/workspace"
        self.ob_values: dict[str, Any] = {}
        self.selected_industry = ""
        self.terms_checked = False
        self.selected_card = ""
        self.selected_radio = ""
        self.clicked_actions: list[str] = []

    def goto(self, url: str, **kwargs: Any) -> dict[str, Any]:
        if self.ob_step < 5 and url.rstrip("/") == self.origin:
            self.url = f"{self.origin}/onboarding/workspace"
        else:
            self.url = url
        return {}

    def fill_selector(self, selector: str, value: str) -> dict[str, Any]:
        self.ob_values[selector] = value
        return {"ok": True, "selector": selector}

    def select_option(self, selector: str, value: str) -> dict[str, Any]:
        self.selected_industry = value
        return {"ok": True, "selector": selector, "value": value}

    def set_checkbox(self, selector: str, checked: bool = True) -> dict[str, Any]:
        self.terms_checked = bool(checked)
        return {"ok": True, "checked": self.terms_checked}

    def click_selector(self, selector: str) -> dict[str, Any]:
        self.clicked_actions.append(selector)
        if selector == "#btn-create-ws" and self.ob_values.get("#ws-name") and self.ob_values.get("#ws-url") and self.selected_industry and self.terms_checked:
            self.ob_step = 2
            self.url = f"{self.origin}/onboarding/role"
        elif selector == "#card-marketing":
            self.selected_card = "marketing"
        elif selector == "#radio-team-small":
            self.selected_radio = "1-5"
        elif selector == "#btn-next-role" and self.selected_card and self.selected_radio:
            self.ob_step = 3
            self.url = f"{self.origin}/onboarding/invite"
        elif selector == "#btn-skip-invite":
            self.ob_step = 4
            self.url = f"{self.origin}/onboarding/plan"
        elif selector == "#btn-start-free":
            self.ob_step = 5
            self.url = f"{self.origin}/dashboard"
        return {"ok": True, "selector": selector}

    def inspect_page(self) -> dict[str, Any]:
        snap = super().inspect_page()
        if self.ob_step >= 5:
            snap["nav_links"] = [
                {"url": f"{self.origin}/dashboard", "pathname": "/dashboard", "text": "Dashboard"},
                {"url": f"{self.origin}/automations", "pathname": "/automations", "text": "Tự động hoá"},
                {"url": f"{self.origin}/content", "pathname": "/content", "text": "Content"},
            ]
        return snap

    def inspect_onboarding(self) -> dict[str, Any]:
        if self.ob_step >= 5:
            return {"detected": False, "url": self.url, "pathname": "/dashboard"}
        if self.ob_step == 1:
            ready = bool(self.ob_values.get("#ws-name") and self.ob_values.get("#ws-url") and self.selected_industry and self.terms_checked)
            return {
                "detected": True,
                "url": self.url,
                "pathname": "/onboarding/workspace",
                "headings": ["Welcome! Create your workspace"],
                "has_captcha": self.captcha_on_ob,
                "is_paywall": False,
                "is_invite_step": False,
                "is_connect_step": False,
                "fingerprint": "step1:workspace",
                "fields": [
                    {"selector": "#ws-name", "role": "workspace_name", "input_type": "text", "current_value": self.ob_values.get("#ws-name", ""), "required": True},
                    {"selector": "#ws-url", "role": "website_url", "input_type": "url", "current_value": self.ob_values.get("#ws-url", ""), "required": True},
                    {"selector": "#ws-fanpage", "role": "social_url", "input_type": "text", "current_value": self.ob_values.get("#ws-fanpage", ""), "required": False},
                    {"selector": "#ws-desc", "role": "description", "input_type": "textarea", "current_value": self.ob_values.get("#ws-desc", ""), "required": False},
                ],
                "selects": [
                    {
                        "selector": "#ws-industry",
                        "role": "industry",
                        "needs_selection": not bool(self.selected_industry),
                        "options": [{"value": "saas", "text": "Software & Marketing"}, {"value": "retail", "text": "Retail"}],
                    }
                ],
                "comboboxes": [],
                "radio_groups": [],
                "choice_groups": [],
                "checkboxes": [
                    {"selector": "#ws-terms", "label": "I agree to Terms", "checked": self.terms_checked, "required": True, "is_terms": True}
                ],
                "advance_buttons": [{"selector": "#btn-create-ws", "text": "Create Workspace", "disabled": not ready}],
                "skip_buttons": [],
                "free_plan_buttons": [],
            }
        if self.ob_step == 2:
            ready = bool(self.selected_card and self.selected_radio)
            return {
                "detected": True,
                "url": self.url,
                "pathname": "/onboarding/role",
                "headings": ["Tell us about your role"],
                "has_captcha": False,
                "is_paywall": False,
                "is_invite_step": False,
                "is_connect_step": False,
                "fingerprint": "step2:role",
                "fields": [],
                "selects": [],
                "comboboxes": [],
                "radio_groups": [
                    {
                        "group": "team_size",
                        "has_selected": bool(self.selected_radio),
                        "options": [{"selector": "#radio-team-small", "label": "1-5 people", "checked": self.selected_radio == "1-5"}],
                    }
                ],
                "choice_groups": [
                    {
                        "has_selected": bool(self.selected_card),
                        "options": [
                            {"selector": "#card-enterprise", "text": "Enterprise $999/mo", "selected": False},
                            {"selector": "#card-marketing", "text": "Marketing & Growth", "selected": self.selected_card == "marketing"},
                        ],
                    }
                ],
                "checkboxes": [],
                "advance_buttons": [{"selector": "#btn-next-role", "text": "Continue", "disabled": not ready}],
                "skip_buttons": [],
                "free_plan_buttons": [],
            }
        if self.ob_step == 3:
            return {
                "detected": True,
                "url": self.url,
                "pathname": "/onboarding/invite",
                "headings": ["Invite your teammates"],
                "has_captcha": False,
                "is_paywall": False,
                "is_invite_step": True,
                "is_connect_step": False,
                "fingerprint": "step3:invite",
                "fields": [{"selector": "#invite-1", "role": "invite_email", "input_type": "email", "current_value": "", "required": False}],
                "selects": [],
                "comboboxes": [],
                "radio_groups": [],
                "choice_groups": [],
                "checkboxes": [],
                "advance_buttons": [{"selector": "#btn-send-invites", "text": "Send Invites", "disabled": True}],
                "skip_buttons": [{"selector": "#btn-skip-invite", "text": "Skip for now", "disabled": False}],
                "free_plan_buttons": [],
            }
        return {
            "detected": True,
            "url": self.url,
            "pathname": "/onboarding/plan",
            "headings": ["Choose your plan"],
            "has_captcha": False,
            "is_paywall": True,
            "is_invite_step": False,
            "is_connect_step": False,
            "fingerprint": "step4:plan",
            "fields": [],
            "selects": [],
            "comboboxes": [],
            "radio_groups": [],
            "choice_groups": [],
            "checkboxes": [],
            "advance_buttons": [],
            "skip_buttons": [],
            "free_plan_buttons": [] if self.hard_paywall else [{"selector": "#btn-start-free", "text": "Start Free Trial", "disabled": False}],
        }


class GmailOtpAndGoogleOAuthTests(unittest.TestCase):
    def _make_temp_sf_root(self, td: str) -> Path:
        root = Path(td)
        (root / "scripts").mkdir(parents=True, exist_ok=True)
        (root / "shared" / "credentials").mkdir(parents=True, exist_ok=True)
        (root / "assessments").mkdir(parents=True, exist_ok=True)
        (root / "factory.yaml").write_text(
            "shared:\n  chrome_profiles:\n    default_profile: web-qa\n    profiles:\n      web-qa:\n        scope: dedicated\n        debug_port: 9226\n",
            encoding="utf-8",
        )
        return root

    def test_extract_verification_from_bilingual_emails_and_ignore_noise(self):
        otp_vi, url_vi, _, _ = extract_verification_from_email(
            subject="OnlyDict - Mã xác thực đăng ký 2026",
            body_html="""
              <html><head><style>.box{color:#123456;}</style></head>
              <body>
                <p>Chào bạn, bản quyền 2026.</p>
                <p>Mã xác thực của bạn là: <strong>849-201</strong></p>
                <a href="https://onlydict.com/unsubscribe">Unsubscribe</a>
                <a href="https://onlydict.com/auth/verify?token=abc999xyz">Xác minh email</a>
              </body></html>
            """,
            site_host="onlydict.com",
        )
        self.assertEqual(otp_vi, "849201")
        self.assertEqual(url_vi, "https://onlydict.com/auth/verify?token=abc999xyz")

        otp_en, url_en, _, _ = extract_verification_from_email(
            subject="Confirm your account",
            body_text="Your verification code is 551908. Expires in 10 minutes. Copyright 2026.",
            site_host="trade.mexxai.com",
        )
        self.assertEqual(otp_en, "551908")
        self.assertEqual(url_en, "")

    def test_poll_gmail_cli_decodes_base64url_payload_and_respects_timestamp(self):
        import base64
        body_raw = base64.urlsafe_b64encode(
            b"Your OnlyDict verification code is 731942. Or click https://onlydict.com/verify?token=tok123"
        ).decode("ascii").rstrip("=")
        fake_messages = [
            {
                "id": "msg_old",
                "internalDate": str(int(1000 * 1000)),
                "payload": {
                    "headers": [
                        {"name": "To", "value": "paduc.work+sfqa-onlydict@gmail.com"},
                        {"name": "Subject", "value": "Old OTP"},
                    ],
                    "mimeType": "text/plain",
                    "body": {"data": base64.urlsafe_b64encode(b"Code: 111111").decode("ascii").rstrip("=")},
                },
            },
            {
                "id": "msg_new",
                "internalDate": str(int(2000 * 1000)),
                "payload": {
                    "headers": [
                        {"name": "To", "value": "paduc.work+sfqa-onlydict@gmail.com"},
                        {"name": "From", "value": "noreply@onlydict.com"},
                        {"name": "Subject", "value": "Verify OnlyDict account"},
                    ],
                    "mimeType": "multipart/alternative",
                    "parts": [{"mimeType": "text/plain", "body": {"data": body_raw}}],
                },
            },
        ]

        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(fake_messages), stderr="")

        art = _poll_gmail_cli_once(
            recipient_email="paduc.work+sfqa-onlydict@gmail.com",
            site_host="onlydict.com",
            since_epoch=1990.0,
            runner=fake_run,
        )
        self.assertIsNotNone(art)
        self.assertTrue(art.found)
        self.assertEqual(art.otp_code, "731942")
        self.assertEqual(art.verify_url, "https://onlydict.com/verify?token=tok123")

    def test_signup_auto_uses_gmail_plus_address_and_completes_split_6box_otp(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._make_temp_sf_root(td)
            fake_driver = _FakeGmailAndOtpDriver(require_email_verify=True, verify_mode="split_otp", expected_otp="849201")
            fake_mail = _FakeMailFetcher(
                email_base="paduc.work@gmail.com",
                artifact=VerificationArtifact(
                    found=True,
                    source="gmail-cli",
                    subject="Verify your email",
                    otp_code="849201",
                ),
            )
            cfg = FlowConfig(
                target_url="https://demo-app.example.com/",
                mode="signup",
                mail_source="auto",
                pacing_scale=0.0,
                sf_root=root,
            )
            flow = BlackBoxWebQAFlow(
                cfg,
                driver_factory=lambda **kw: fake_driver,
                mail_fetcher=fake_mail,
                sleep_fn=lambda _: None,
            )
            report = flow.execute()
            self.assertEqual(report["verdict"], "PASS", json.dumps(report["steps"], indent=2))
            self.assertTrue(fake_mail.last_recipient.startswith("paduc.work+sfqa-"))
            self.assertTrue(fake_mail.last_recipient.endswith("@gmail.com"))
            self.assertTrue(report["summary"]["reload_persisted"])
            # OTP code itself must be redacted from saved report!
            report_json = Path(report["artifacts"]["report_json"]).read_text(encoding="utf-8")
            self.assertNotIn("849201", report_json)

    def test_signup_auto_completes_gmail_activation_link(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._make_temp_sf_root(td)
            fake_driver = _FakeGmailAndOtpDriver(require_email_verify=True, verify_mode="link")
            fake_mail = _FakeMailFetcher(
                email_base="paduc.work@gmail.com",
                artifact=VerificationArtifact(
                    found=True,
                    source="gmail-cli",
                    subject="Activate your account",
                    verify_url="https://demo-app.example.com/verify?token=good-token",
                ),
            )
            cfg = FlowConfig(
                target_url="https://demo-app.example.com/",
                mode="signup",
                mail_source="auto",
                pacing_scale=0.0,
                sf_root=root,
            )
            flow = BlackBoxWebQAFlow(
                cfg,
                driver_factory=lambda **kw: fake_driver,
                mail_fetcher=fake_mail,
                sleep_fn=lambda _: None,
            )
            report = flow.execute()
            self.assertEqual(report["verdict"], "PASS", json.dumps(report["steps"], indent=2))
            self.assertEqual(report["summary"]["final_auth_state"], "authenticated")
            self.assertTrue(report["summary"]["reload_persisted"])

    def test_google_oauth_popup_login_and_roundtrip_pass(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._make_temp_sf_root(td)
            fake_driver = _FakeGmailAndOtpDriver(oauth_only=True, google_signed_in=True)
            fake_mail = _FakeMailFetcher(email_base="paduc.work@gmail.com")
            cfg = FlowConfig(
                target_url="https://demo-app.example.com/",
                mode="full",
                auth_provider="google",
                verify_roundtrip=True,
                pacing_scale=0.0,
                sf_root=root,
            )
            flow = BlackBoxWebQAFlow(
                cfg,
                driver_factory=lambda **kw: fake_driver,
                mail_fetcher=fake_mail,
                sleep_fn=lambda _: None,
            )
            report = flow.execute()
            self.assertEqual(report["verdict"], "PASS", json.dumps(report["steps"], indent=2))
            self.assertEqual(report["summary"]["final_auth_state"], "authenticated")
            self.assertEqual(report["summary"]["account_email"], "paduc.work@gmail.com")
            self.assertTrue(report["summary"]["reload_persisted"])
            self.assertTrue(report["summary"]["roundtrip_verified"])

    def test_google_oauth_blocks_cleanly_when_chrome_profile_not_signed_in(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._make_temp_sf_root(td)
            fake_driver = _FakeGmailAndOtpDriver(oauth_only=True, google_signed_in=False)
            fake_mail = _FakeMailFetcher(email_base="paduc.work@gmail.com")
            cfg = FlowConfig(
                target_url="https://demo-app.example.com/",
                mode="login",
                auth_provider="google",
                pacing_scale=0.0,
                sf_root=root,
            )
            flow = BlackBoxWebQAFlow(
                cfg,
                driver_factory=lambda **kw: fake_driver,
                mail_fetcher=fake_mail,
                sleep_fn=lambda _: None,
            )
            report = flow.execute()
            self.assertEqual(report["verdict"], "BLOCKED")
            self.assertTrue(any(b["code"] == "needs_google_profile_signin" for b in report["blockers"]))

    def test_ensure_auth_mode_session_reuse_auto_signup_and_google_oauth_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._make_temp_sf_root(td)

            # 1. Existing Chrome session reuse (zero re-login needed)
            drv_reused = _FakeWebAppDriver(initial_logged_in=True)
            rep_reused = BlackBoxWebQAFlow(
                FlowConfig(
                    target_url="https://demo-app.example.com/",
                    mode="ensure_auth",
                    keep_open=True,
                    pacing_scale=0.0,
                    sf_root=root,
                ),
                driver_factory=lambda **kw: drv_reused,
                sleep_fn=lambda _: None,
            ).execute()
            self.assertEqual(rep_reused["verdict"], "PASS", json.dumps(rep_reused["steps"], indent=2))
            self.assertEqual(rep_reused["summary"]["auth_outcome"], "reused_session")
            self.assertTrue(rep_reused["summary"]["authenticated"])
            self.assertTrue(rep_reused["summary"]["live_tab_ready"])
            self.assertTrue(rep_reused["summary"]["reload_persisted"])

            # 2. Unauthenticated OAuth-only site in `auto` mode -> automatically completes Google OAuth!
            drv_oauth = _FakeGmailAndOtpDriver(
                origin="https://oauth-app.example.com",
                oauth_only=True,
                google_signed_in=True,
            )
            fake_mail = _FakeMailFetcher(email_base="paduc.work@gmail.com")
            rep_oauth = BlackBoxWebQAFlow(
                FlowConfig(
                    target_url="https://oauth-app.example.com/",
                    mode="ensure_auth",
                    auth_provider="auto",
                    keep_open=True,
                    pacing_scale=0.0,
                    sf_root=root,
                ),
                driver_factory=lambda **kw: drv_oauth,
                mail_fetcher=fake_mail,
                sleep_fn=lambda _: None,
            ).execute()
            self.assertEqual(rep_oauth["verdict"], "PASS", json.dumps(rep_oauth["steps"], indent=2))
            self.assertTrue(rep_oauth["summary"]["authenticated"])
            self.assertTrue(rep_oauth["summary"]["live_tab_ready"])
            self.assertEqual(rep_oauth["summary"]["account_email"], "paduc.work@gmail.com")

            # 3. Unauthenticated email+OTP site in `ensure_auth` mode -> auto-registers + Gmail OTP!
            drv_otp = _FakeGmailAndOtpDriver(
                origin="https://otp-app.example.com",
                require_email_verify=True,
                verify_mode="split_otp",
                expected_otp="654321",
            )
            mail_otp = _FakeMailFetcher(
                email_base="paduc.work@gmail.com",
                artifact=VerificationArtifact(
                    found=True,
                    source="gmail-cli",
                    subject="Verify your email",
                    otp_code="654321",
                ),
            )
            rep_otp = BlackBoxWebQAFlow(
                FlowConfig(
                    target_url="https://otp-app.example.com/",
                    mode="ensure_auth",
                    auth_provider="auto",
                    keep_open=True,
                    pacing_scale=0.0,
                    sf_root=root,
                ),
                driver_factory=lambda **kw: drv_otp,
                mail_fetcher=mail_otp,
                sleep_fn=lambda _: None,
            ).execute()
            self.assertEqual(rep_otp["verdict"], "PASS", json.dumps(rep_otp["steps"], indent=2))
            self.assertTrue(rep_otp["summary"]["authenticated"])
            self.assertTrue(rep_otp["summary"]["live_tab_ready"])
            self.assertTrue(rep_otp["summary"]["reload_persisted"])

    def test_onboarding_inspector_js_syntax_valid_in_node(self):
        from web_qa import INSPECT_ONBOARDING_JS, INSPECT_OPEN_LISTBOX_OPTIONS_JS

        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not available")
        for name, script in (
            ("INSPECT_ONBOARDING_JS", INSPECT_ONBOARDING_JS),
            ("INSPECT_OPEN_LISTBOX_OPTIONS_JS", INSPECT_OPEN_LISTBOX_OPTIONS_JS),
        ):
            proc = subprocess.run(
                [node_bin, "-e", f"new Function({json.dumps(script)});"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, f"{name} JS syntax error: {proc.stderr}")

    def test_multi_step_onboarding_fills_workspace_select_cards_and_skips_invite(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._make_temp_sf_root(td)

            # 1. Full 4-step onboarding auto-completion (workspace -> role/cards -> skip invite -> free plan -> /dashboard)
            drv = _FakeOnboardingDriver()
            rep = BlackBoxWebQAFlow(
                FlowConfig(
                    target_url="https://saas-onboard.example.com/",
                    mode="ensure_auth",
                    keep_open=True,
                    pacing_scale=0.0,
                    sf_root=root,
                    onboarding_profile={"org_name": "DigiGrowth Studio", "website_url": "https://digigrowth.example.com"},
                ),
                driver_factory=lambda **kw: drv,
                sleep_fn=lambda _: None,
            ).execute()
            self.assertEqual(rep["verdict"], "PASS", json.dumps(rep["steps"], indent=2))
            self.assertEqual(rep["summary"]["onboarding_status"], "completed")
            self.assertEqual(rep["summary"]["onboarding_steps_completed"], 4)
            self.assertEqual(drv.ob_values.get("#ws-name"), "DigiGrowth Studio")
            self.assertEqual(drv.ob_values.get("#ws-url"), "https://digigrowth.example.com")
            self.assertNotIn("#ws-fanpage", drv.ob_values)
            self.assertEqual(drv.selected_industry, "saas")
            self.assertEqual(drv.selected_card, "marketing")
            self.assertNotIn("#card-enterprise", drv.clicked_actions)
            self.assertNotIn("#invite-1", drv.ob_values)
            self.assertEqual(drv.url, "https://saas-onboard.example.com/dashboard")
            self.assertEqual(rep["summary"]["final_url"], "https://saas-onboard.example.com/dashboard")
            nav_paths = [n.get("pathname") for n in ((rep.get("blueprint") or {}).get("nav_links") or [])]
            self.assertIn("/automations", nav_paths)

            # 2. Mandatory credit-card paywall with NO free/skip option -> BLOCKED cleanly!
            drv_pay = _FakeOnboardingDriver(hard_paywall=True)
            rep_pay = BlackBoxWebQAFlow(
                FlowConfig(
                    target_url="https://saas-onboard.example.com/",
                    mode="ensure_auth",
                    pacing_scale=0.0,
                    sf_root=root,
                ),
                driver_factory=lambda **kw: drv_pay,
                sleep_fn=lambda _: None,
            ).execute()
            self.assertEqual(rep_pay["verdict"], "BLOCKED")
            self.assertTrue(any(b["code"] == "onboarding_paywall" for b in rep_pay["blockers"]))

            # 3. CAPTCHA during onboarding -> BLOCKED cleanly (never bypassed!)
            drv_cap = _FakeOnboardingDriver(captcha_on_ob=True)
            rep_cap = BlackBoxWebQAFlow(
                FlowConfig(
                    target_url="https://saas-onboard.example.com/",
                    mode="ensure_auth",
                    pacing_scale=0.0,
                    sf_root=root,
                ),
                driver_factory=lambda **kw: drv_cap,
                sleep_fn=lambda _: None,
            ).execute()
            self.assertEqual(rep_cap["verdict"], "BLOCKED")
            self.assertTrue(any(b["code"] == "captcha_on_onboarding" for b in rep_cap["blockers"]))


class _FakeTotpWebAppDriver(_FakeWebAppDriver):
    """Simulates a generic SPA with 2-step email -> password -> TOTP 2FA login and /settings/security enrollment."""

    def __init__(
        self,
        *,
        origin: str = "https://twofa-app.example.com",
        totp_secret: str = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        two_factor_enabled: bool = True,
        reject_first_totp_status: int | None = None,
        clock_fn: Any = None,
        split_otp: bool = False,
    ) -> None:
        super().__init__(origin=origin)
        self.totp_secret = totp_secret
        self.two_factor_enabled = two_factor_enabled
        self.reject_first_totp_status = reject_first_totp_status
        self.clock_fn = clock_fn or (lambda: 1700000010.0)
        self.split_otp = split_otp
        self.login_step: str = "email"  # email | password | totp
        self.setup_modal: str | None = None  # None | password | qr
        self.totp_attempts: int = 0
        self.used_counters: list[int] = []
        self.blur_applied: bool = False
        self.blur_restored: bool = False
        self.trust_device_checked: bool = False
        self.pending_email: str = ""

    def goto(self, url: str, **kwargs: Any) -> dict[str, Any]:
        super().goto(url, **kwargs)
        self.setup_modal = None
        self.login_step = "email"
        return {"frameId": "main"}

    def get_current_url(self) -> str:
        return self.url

    def eval_js(self, expression: str, **kwargs: Any) -> Any:
        from web_qa import INSPECT_TOTP_SETUP_JS

        if expression == INSPECT_TOTP_SETUP_JS or "RE_2FA_CONTEXT" in expression:
            on_security = "/settings/security" in self.url
            if self.setup_modal == "password":
                return {
                    "url": self.url,
                    "has_open_modal": True,
                    "scope_looks_like_2fa": True,
                    "status": "unknown",
                    "has_qr": False,
                    "qr_kind": "",
                    "has_password_prompt": True,
                    "password_selector": "#setup-2fa-pwd",
                    "has_otp_input": False,
                    "otpauth_uri": "",
                    "manual_secret": "",
                    "setup_triggers": [],
                    "disable_triggers": [],
                    "reveal_secret_triggers": [],
                    "security_links": [],
                    "redact_selectors": [],
                }
            if self.setup_modal == "qr":
                return {
                    "url": self.url,
                    "has_open_modal": True,
                    "scope_looks_like_2fa": True,
                    "status": "unknown",
                    "has_qr": True,
                    "qr_kind": "img",
                    "has_password_prompt": False,
                    "password_selector": "",
                    "has_otp_input": True,
                    "otpauth_uri": f"otpauth://totp/TwoFaApp:{self.pending_email or 'qa@example.com'}?secret={self.totp_secret}&issuer=TwoFaApp",
                    "manual_secret": self.totp_secret,
                    "setup_triggers": [],
                    "disable_triggers": [],
                    "reveal_secret_triggers": [],
                    "security_links": [],
                    "redact_selectors": ["#qr-img", "#manual-secret"],
                }
            return {
                "url": self.url,
                "has_open_modal": False,
                "scope_looks_like_2fa": on_security,
                "status": ("enabled" if self.two_factor_enabled else "disabled") if on_security else "unknown",
                "has_qr": False,
                "qr_kind": "",
                "has_password_prompt": False,
                "password_selector": "",
                "has_otp_input": False,
                "otpauth_uri": "",
                "manual_secret": "",
                "setup_triggers": [{"selector": "#btn-enable-2fa", "text": "Thiết lập 2FA", "tag": "button", "role": "", "in_modal": False}] if (on_security and not self.two_factor_enabled) else [],
                "disable_triggers": [{"selector": "#btn-disable-2fa", "text": "Tắt 2FA", "tag": "button", "role": "", "in_modal": False}] if (on_security and self.two_factor_enabled) else [],
                "reveal_secret_triggers": [],
                "security_links": [{"selector": "#lnk-security", "text": "Bảo mật", "href": "/settings/security", "in_modal": False}] if not on_security else [],
                "redact_selectors": [],
            }
        if "blur(18px)" in expression:
            self.blur_applied = True
            return None
        if "data-sf-prev-filter" in expression:
            self.blur_restored = True
            return None
        return None

    def set_checkbox(self, selector: str, checked: bool = True) -> dict[str, Any]:
        if selector == "#chk-trust-device":
            self.trust_device_checked = bool(checked)
        return super().set_checkbox(selector, checked)

    def _emit_post(self, path: str, status: int) -> None:
        req_id = f"req-{len(self.telemetry.api_responses) + 1}-{status}"
        self.telemetry.on_cdp_event("Network.requestWillBeSent", {"requestId": req_id, "type": "Fetch", "request": {"url": f"{self.origin}{path}", "method": "POST"}})
        self.telemetry.on_cdp_event("Network.responseReceived", {"requestId": req_id, "type": "Fetch", "response": {"url": f"{self.origin}{path}", "status": status}})

    def _read_entered_otp(self) -> str:
        if self.split_otp:
            return "".join(str(self.inputs.get(f"#otp-d-{i}") or "") for i in range(6))
        return str(self.inputs.get("#otp-input") or "")

    def click_selector(self, selector: str) -> dict[str, Any]:
        from web_qa import generate_totp

        self.alerts = []
        if selector == "#btn-open-signin":
            self.modal = "login"
            self.login_step = "email"
            return {"ok": True}
        if selector == "#btn-email-next":
            self.pending_email = str(self.inputs.get("#login-email") or "")
            self.login_step = "password"
            return {"ok": True}
        if selector == "#btn-pwd-submit":
            email = str(self.inputs.get("#login-email") or self.pending_email)
            pwd = str(self.inputs.get("#login-password") or "")
            if self.registered_users.get(email) != pwd:
                self.alerts = ["Invalid email or password"]
                self._emit_post("/api/auth/sign-in/email", 401)
                return {"ok": True}
            self.pending_email = email
            if self.two_factor_enabled:
                # Pending 2FA cookie contains "auth" (like Better Auth) and must NOT be treated as logged in
                self.cookies.add("__Secure-better-auth.two_factor")
                self.login_step = "totp"
                self._emit_post("/api/auth/sign-in/email", 200)
            else:
                self.cookies.add("session_id")
                self.logged_in = True
                self.modal = None
                self._emit_post("/api/auth/sign-in/email", 200)
            return {"ok": True}
        if selector == "#btn-otp-submit":
            entered = self._read_entered_otp()
            self.totp_attempts += 1
            if self.reject_first_totp_status is not None and self.totp_attempts == 1:
                st = self.reject_first_totp_status
                self.alerts = ["Nhập sai quá nhiều lần." if st == 429 else "Mã xác thực không đúng hoặc đã hết hạn."]
                self._emit_post("/api/auth/two-factor/verify-totp", st)
                return {"ok": True}
            expected = generate_totp(self.totp_secret, for_time=float(self.clock_fn()))
            if entered == expected.code and expected.counter not in self.used_counters:
                self.used_counters.append(expected.counter)
                if self.setup_modal == "qr":
                    self.two_factor_enabled = True
                    self.setup_modal = None
                else:
                    self.cookies.discard("__Secure-better-auth.two_factor")
                    self.cookies.add("session_id")
                    self.logged_in = True
                    self.modal = None
                self._emit_post("/api/auth/two-factor/verify-totp", 200)
            else:
                self.alerts = ["Mã xác thực không đúng hoặc đã hết hạn."]
                self._emit_post("/api/auth/two-factor/verify-totp", 400)
            return {"ok": True}
        if selector == "#btn-enable-2fa":
            self.setup_modal = "password"
            return {"ok": True}
        if selector == "#btn-setup-pwd-next":
            if self.inputs.get("#setup-2fa-pwd") == self.registered_users.get(self.pending_email):
                self.setup_modal = "qr"
                self._emit_post("/api/auth/two-factor/enable", 200)
            else:
                self.alerts = ["Mật khẩu hiện tại không đúng."]
                self._emit_post("/api/auth/two-factor/enable", 400)
            return {"ok": True}
        if selector == "#btn-logout":
            self.logged_in = False
            self.cookies.clear()
            self.url = f"{self.origin}/"
            self.setup_modal = None
            return {"ok": True}
        return super().click_selector(selector)

    def inspect_page(self) -> dict[str, Any]:
        from urllib.parse import urlparse

        forms: list[dict[str, Any]] = []
        totp_2fa = False
        totp_hints: list[str] = []
        oauth_trigs: list[dict[str, Any]] = []
        login_trigs: list[dict[str, Any]] = []
        logout_trigs: list[dict[str, Any]] = []

        if self.logged_in:
            logout_trigs = [{"selector": "#btn-logout", "text": "Đăng xuất", "in_header": True, "in_modal": False}]
        else:
            login_trigs = [{"selector": "#btn-open-signin", "text": "Đăng nhập", "in_header": True, "in_modal": False}]

        def _otp_form_dict(heading: str, include_trust: bool) -> dict[str, Any]:
            if self.split_otp:
                flds = [{"selector": f"#otp-d-{i}", "role": "otp_digit", "otp_index": i, "input_type": "text", "disabled": False} for i in range(6)]
                roles = ["otp_digit"]
            else:
                flds = [{"selector": "#otp-input", "role": "otp_code", "input_type": "text", "disabled": False}]
                roles = ["otp_code"]
            if include_trust:
                flds.append({"selector": "#chk-trust-device", "role": "trust_device_checkbox", "input_type": "checkbox", "disabled": False})
                roles.append("trust_device_checkbox")
            return {
                "form_kind": "otp",
                "is_split_otp": self.split_otp,
                "in_modal": True,
                "heading": heading,
                "field_roles": roles,
                "fields": flds,
                "submit_button": {"selector": "#btn-otp-submit", "text": "Xác nhận", "disabled": False},
                "trust_device_selector": "#chk-trust-device" if include_trust else None,
            }

        if self.modal == "login":
            oauth_trigs = [{"selector": "#btn-google", "text": "Tiếp tục với Google", "provider": "google", "in_modal": True}]
            if self.login_step == "email":
                forms.append({
                    "form_kind": "login",
                    "is_combined_auth": True,
                    "in_modal": True,
                    "heading": "Đăng nhập hoặc đăng ký",
                    "field_roles": ["email"],
                    "fields": [{"selector": "#login-email", "role": "email", "input_type": "email", "disabled": False}],
                    "submit_button": {"selector": "#btn-email-next", "text": "Tiếp tục", "disabled": False},
                })
            elif self.login_step == "password":
                forms.append({
                    "form_kind": "login",
                    "in_modal": True,
                    "heading": "Nhập mật khẩu",
                    "field_roles": ["password"],
                    "fields": [{"selector": "#login-password", "role": "password", "input_type": "password", "disabled": False}],
                    "submit_button": {"selector": "#btn-pwd-submit", "text": "Đăng nhập", "disabled": False},
                })
            elif self.login_step == "totp":
                totp_2fa = True
                totp_hints = ["Xác thực hai lớp", "Mở Google Authenticator và nhập mã 6 chữ số."]
                forms.append(_otp_form_dict("Xác thực hai lớp", include_trust=True))

        if self.setup_modal == "password":
            forms.append({
                "form_kind": "login",
                "in_modal": True,
                "heading": "Xác nhận mật khẩu",
                "field_roles": ["password"],
                "fields": [{"selector": "#setup-2fa-pwd", "role": "password", "input_type": "password", "disabled": False}],
                "submit_button": {"selector": "#btn-setup-pwd-next", "text": "Tiếp tục", "disabled": False},
            })
        elif self.setup_modal == "qr":
            forms.append(_otp_form_dict("Quét mã QR xác thực", include_trust=False))

        state = "authenticated" if self.logged_in else ("unauthenticated" if (login_trigs or forms) else "unknown")
        return {
            "url": self.url,
            "origin": self.origin,
            "pathname": urlparse(self.url).path or "/",
            "title": "TwoFaApp",
            "has_open_modal": bool(self.modal or self.setup_modal),
            "visible_text_len": 200,
            "body_text_sample": "TwoFaApp workspace",
            "headings": ["TwoFaApp"],
            "error_overlay": {"detected": False, "reasons": []},
            "gates": {
                "captcha_detected": False,
                "captcha_solved": False,
                "captcha_providers": [],
                "email_verification_detected": False,
                "email_verification_hints": [],
                "totp_2fa_detected": totp_2fa,
                "totp_2fa_hints": totp_hints,
                "oauth_only_detected": False,
            },
            "auth_state": {"state": state, "confidence": 0.9, "authenticated_signals": [], "unauthenticated_signals": []},
            "triggers": {"login": login_trigs, "signup": [], "logout": logout_trigs, "oauth": oauth_trigs, "account_menu": []},
            "forms": forms,
            "alerts": list(self.alerts),
            "explore_targets": {"nav_links": [], "tabs": [], "search_inputs": [], "safe_buttons": []},
        }


class TotpTwoFactorTests(unittest.TestCase):
    def _make_temp_sf_root(self, td: str) -> Path:
        root = Path(td)
        (root / "shared" / "credentials").mkdir(parents=True, exist_ok=True)
        (root / "assessments").mkdir(parents=True, exist_ok=True)
        (root / "factory.yaml").write_text("shared:\n  chrome_profiles:\n    default_profile: web-qa\n", encoding="utf-8")
        return root

    def test_totp_rfc6238_vectors_and_otpauth_uri(self):
        import base64
        from web_qa import generate_totp, normalize_totp_secret, parse_totp_config

        # RFC 6238 Appendix B ASCII secrets
        sha1_secret = base64.b32encode(b"12345678901234567890").decode("ascii")
        sha256_secret = base64.b32encode(b"12345678901234567890123456789012").decode("ascii")
        sha512_secret = base64.b32encode(b"1234567890123456789012345678901234567890123456789012345678901234").decode("ascii")

        for ts, exp1, exp256, exp512 in (
            (59, "94287082", "46119246", "90693936"),
            (1111111109, "07081804", "68084774", "25091201"),
            (1234567890, "89005924", "91819424", "93441116"),
            (2000000000, "69279037", "90698825", "38618901"),
            (20000000000, "65353130", "77737706", "47863826"),
        ):
            self.assertEqual(generate_totp(sha1_secret, for_time=ts, digits=8, period=30, algorithm="SHA1").code, exp1)
            self.assertEqual(generate_totp(sha256_secret, for_time=ts, digits=8, period=30, algorithm="SHA256").code, exp256)
            self.assertEqual(generate_totp(sha512_secret, for_time=ts, digits=8, period=30, algorithm="SHA512").code, exp512)

        # Normalization (spaces, hyphens, lowercase, padding) & otpauth:// URI
        grouped = "jbsw-y3dp ehpk 3pxp==="
        self.assertEqual(normalize_totp_secret(grouped), "JBSWY3DPEHPK3PXP")
        uri = f"otpauth://totp/Acme:qa%40example.com?secret={sha256_secret}&issuer=Acme&algorithm=SHA256&digits=8&period=30"
        cfg = parse_totp_config(uri)
        self.assertEqual((cfg.digits, cfg.period, cfg.algorithm, cfg.issuer), (8, 30, "SHA256", "Acme"))
        self.assertEqual(generate_totp(cfg, for_time=59).code, "46119246")
        self.assertNotIn(sha256_secret, json.dumps(cfg.to_safe_dict()))

        # Invalid secret / hotp rejected without echoing secret
        bad = "NOT-VALID-BASE32-SECRET-0189!"
        with self.assertRaises(ValueError) as ctx:
            normalize_totp_secret(bad)
        self.assertNotIn(bad, str(ctx.exception))
        with self.assertRaises(ValueError):
            parse_totp_config(f"otpauth://hotp/Acme:qa?secret={sha1_secret}&counter=1")

    def test_totp_wait_and_generate_fresh_step_and_extract(self):
        from web_qa import extract_totp_secret_from_text, wait_and_generate_totp

        sec = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
        now = [1700000008.0]  # 1700000008 % 30 == 28 -> remaining == 2s (< 6s)
        slept: list[float] = []

        def fake_sleep(dt: float) -> None:
            slept.append(dt)
            now[0] += dt

        c1 = wait_and_generate_totp(sec, min_remaining_seconds=6.0, now_fn=lambda: now[0], sleep_fn=fake_sleep)
        self.assertGreaterEqual(c1.remaining_seconds, 6.0)
        self.assertTrue(slept)

        # Requesting exclude_counter == c1.counter forces waiting into the next 30s window
        c2 = wait_and_generate_totp(sec, min_remaining_seconds=6.0, exclude_counter=c1.counter, now_fn=lambda: now[0], sleep_fn=fake_sleep)
        self.assertGreater(c2.counter, c1.counter)

        self.assertEqual(extract_totp_secret_from_text("Manual key: JBSW Y3DP EHPK 3PXP JBSW Y3DP"), "JBSWY3DPEHPK3PXPJBSWY3DP")
        self.assertTrue((extract_totp_secret_from_text(f"Link otpauth://totp/App:u?secret={sec}&issuer=App.") or "").startswith("otpauth://totp/"))
        self.assertIsNone(extract_totp_secret_from_text("Open AUTHENTICATORAPP on your phone"))
        self.assertIsNone(extract_totp_secret_from_text("OPEN YOUR AUTH CODE NOW"))

    def test_vault_totp_persistence_preserve_and_redaction(self):
        from web_qa import AccountVault, redact_secrets_in_obj, redact_text

        with tempfile.TemporaryDirectory() as td:
            root = self._make_temp_sf_root(td)
            vault = AccountVault(sf_root=root)
            sec = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
            saved = vault.save_account(
                "https://app.example.com",
                {"email": "qa@example.com", "password": "SuperPassword!123", "totp_secret": sec},
            )
            self.assertTrue(saved["has_totp"])
            self.assertEqual(saved["password"], "<REDACTED>")
            self.assertEqual(saved["totp_secret"], "<REDACTED>")

            # Re-saving without totp_secret preserves existing secret
            vault.save_account("https://app.example.com", {"email": "qa@example.com", "password": "NewPassword!456"})
            full = vault.get_latest_account("https://app.example.com", include_secrets=True)
            assert full is not None
            self.assertEqual(full["totp_secret"], sec)

            # Clear via update_totp
            self.assertTrue(vault.update_totp("https://app.example.com", "qa@example.com", None))
            after = vault.get_latest_account("https://app.example.com", include_secrets=False)
            assert after is not None
            self.assertFalse(after["has_totp"])

            # Redaction strips otpauth URI & totp_secret keys
            raw_txt = f"uri=otpauth://totp/App:qa?secret={sec}&issuer=App totp_secret={sec}"
            self.assertNotIn(sec, redact_text(raw_txt))
            red = redact_secrets_in_obj({"totp_secret": sec, "manual_secret": sec, "backup_codes": ["aaa"], "safe": "ok"})
            self.assertEqual((red["totp_secret"], red["manual_secret"], red["backup_codes"], red["safe"]), ("<REDACTED>", "<REDACTED>", "<REDACTED>", "ok"))

    def test_totp_setup_inspector_js_syntax_valid_in_node(self):
        from web_qa import INSPECT_PAGE_JS, INSPECT_TOTP_SETUP_JS

        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not available")
        for name, script in (("INSPECT_TOTP_SETUP_JS", INSPECT_TOTP_SETUP_JS), ("INSPECT_PAGE_JS", INSPECT_PAGE_JS)):
            proc = subprocess.run([node_bin, "-e", f"new Function({json.dumps(script)});"], capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, 0, f"{name} JS syntax error: {proc.stderr}")

    def test_mission_auth_sanitize_strips_totp_secret_and_infers_2fa(self):
        from web_qa import AccountVault

        dash_dir = str(Path(__file__).resolve().parent.parent / "dashboard")
        if dash_dir not in sys.path:
            sys.path.insert(0, dash_dir)
        from control_plane.mission_blackbox_auth import (
            _infer_auth_method,
            build_mission_auth_instructions,
            sanitize_mission_auth_config,
        )

        with tempfile.TemporaryDirectory() as td:
            root = self._make_temp_sf_root(td)
            sec = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
            sanitized = sanitize_mission_auth_config(
                root,
                "https://app.example.com/login",
                {
                    "blackbox_email": "qa@example.com",
                    "blackbox_password": "SuperPassword!123",
                    "blackbox_totp_secret": sec,
                    "totp_uri": f"otpauth://totp/App:qa?secret={sec}",
                    "blackbox_totp_trust_device": True,
                },
            )
            self.assertNotIn(sec, json.dumps(sanitized))
            self.assertNotIn("SuperPassword!123", json.dumps(sanitized))
            self.assertTrue(sanitized.get("blackbox_totp_in_vault"))
            self.assertTrue(sanitized.get("blackbox_totp_trust_device"))
            rec = AccountVault(sf_root=root).get_latest_account("https://app.example.com", include_secrets=True)
            assert rec is not None
            self.assertEqual(rec.get("totp_secret"), sec)

            self.assertEqual(
                _infer_auth_method({
                    "summary": {"authenticated": True, "totp_2fa_used": True},
                    "steps": [{"phase": "login", "action": "verify_login", "status": "ok"}],
                }),
                "email_password_2fa",
            )
            instr = build_mission_auth_instructions(
                chrome_profile="web-qa",
                cdp_port=9226,
                target_url="https://app.example.com",
                blockers=[{"code": "needs_totp_2fa", "message": "missing"}],
            )
            self.assertIn("set-totp", instr)

    def test_login_2step_with_totp_2fa_and_pending_cookie(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            root = self._make_temp_sf_root(td)
            sec = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
            now = [1700000015.0]  # remaining = 25s
            drv = _FakeTotpWebAppDriver(totp_secret=sec, two_factor_enabled=True, clock_fn=lambda: now[0], split_otp=True)
            drv.registered_users["qa@example.com"] = "StrongPass!12345"

            with mock.patch("web_qa.totp.time.time", side_effect=lambda: now[0]):
                rep = BlackBoxWebQAFlow(
                    FlowConfig(
                        target_url="https://twofa-app.example.com/",
                        mode="login",
                        auth_provider="email",
                        mail_source="none",
                        email="qa@example.com",
                        password="StrongPass!12345",
                        totp_secret=sec,
                        totp_trust_device=True,
                        auto_register=False,
                        auto_onboarding=False,
                        pacing_scale=0.0,
                        sf_root=root,
                    ),
                    driver_factory=lambda **kw: drv,
                    sleep_fn=lambda dt: now.__setitem__(0, now[0] + dt),
                ).execute()

            self.assertEqual(rep["verdict"], "PASS", json.dumps(rep["steps"], indent=2))
            self.assertTrue(rep["summary"]["authenticated"])
            self.assertTrue(rep["summary"]["totp_2fa_used"])
            self.assertTrue(rep["summary"]["reload_persisted"])
            self.assertTrue(drv.trust_device_checked)
            self.assertEqual(drv.totp_attempts, 1)
            # Raw secret must never appear in persisted report files
            report_json = Path(rep["artifacts"]["report_json"]).read_text(encoding="utf-8")
            report_md = Path(rep["artifacts"]["report_md"]).read_text(encoding="utf-8")
            self.assertNotIn(sec, report_json)
            self.assertNotIn(sec, report_md)

    def test_login_totp_missing_secret_blocks_cleanly_without_polling_gmail(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._make_temp_sf_root(td)
            drv = _FakeTotpWebAppDriver(two_factor_enabled=True)
            drv.registered_users["qa@example.com"] = "StrongPass!12345"
            mail = _FakeMailFetcher(artifact=None)

            rep = BlackBoxWebQAFlow(
                FlowConfig(
                    target_url="https://twofa-app.example.com/",
                    mode="login",
                    auth_provider="email",
                    email="qa@example.com",
                    password="StrongPass!12345",
                    auto_register=False,
                    auto_onboarding=False,
                    pacing_scale=0.0,
                    sf_root=root,
                ),
                driver_factory=lambda **kw: drv,
                mail_fetcher=mail,
                sleep_fn=lambda _: None,
            ).execute()

            self.assertEqual(rep["verdict"], "BLOCKED")
            self.assertFalse(rep["summary"]["authenticated"])
            self.assertEqual([b["code"] for b in rep["blockers"]], ["needs_totp_2fa"])
            self.assertEqual(mail.last_recipient, "")

    def test_login_totp_retry_once_and_no_retry_on_429(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            root = self._make_temp_sf_root(td)
            sec = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"

            # 1. HTTP 400 on first attempt -> waits for next window, retries once, succeeds
            now1 = [1700000015.0]
            drv1 = _FakeTotpWebAppDriver(totp_secret=sec, two_factor_enabled=True, reject_first_totp_status=400, clock_fn=lambda: now1[0])
            drv1.registered_users["qa@example.com"] = "StrongPass!12345"
            with mock.patch("web_qa.totp.time.time", side_effect=lambda: now1[0]):
                rep1 = BlackBoxWebQAFlow(
                    FlowConfig(
                        target_url="https://twofa-app.example.com/",
                        mode="login",
                        auth_provider="email",
                        mail_source="none",
                        email="qa@example.com",
                        password="StrongPass!12345",
                        totp_secret=sec,
                        auto_register=False,
                        auto_onboarding=False,
                        pacing_scale=0.0,
                        sf_root=root,
                    ),
                    driver_factory=lambda **kw: drv1,
                    sleep_fn=lambda dt: now1.__setitem__(0, now1[0] + dt),
                ).execute()
            self.assertEqual(drv1.totp_attempts, 2)
            self.assertTrue(rep1["summary"]["authenticated"])
            self.assertIn(rep1["verdict"], ("PASS", "WARN"))

            # 2. HTTP 429 rate limit -> stops immediately (1 attempt only, never hammers lockout)
            now2 = [1700000115.0]
            drv2 = _FakeTotpWebAppDriver(totp_secret=sec, two_factor_enabled=True, reject_first_totp_status=429, clock_fn=lambda: now2[0])
            drv2.registered_users["qa@example.com"] = "StrongPass!12345"
            with mock.patch("web_qa.totp.time.time", side_effect=lambda: now2[0]):
                rep2 = BlackBoxWebQAFlow(
                    FlowConfig(
                        target_url="https://twofa-app.example.com/",
                        mode="login",
                        auth_provider="email",
                        mail_source="none",
                        email="qa@example.com",
                        password="StrongPass!12345",
                        totp_secret=sec,
                        auto_register=False,
                        auto_onboarding=False,
                        pacing_scale=0.0,
                        sf_root=root,
                    ),
                    driver_factory=lambda **kw: drv2,
                    sleep_fn=lambda dt: now2.__setitem__(0, now2[0] + dt),
                ).execute()
            self.assertEqual(drv2.totp_attempts, 1)
            self.assertEqual(rep2["verdict"], "FAIL")

    def test_setup_2fa_mode_and_roundtrip_relogin_with_fresh_totp(self):
        from unittest import mock
        from web_qa import AccountVault

        with tempfile.TemporaryDirectory() as td:
            root = self._make_temp_sf_root(td)
            sec = "MZXW6YTBOI5W24LPOVZWK4TBMVZXIZLO"
            now = [1700000015.0]
            drv = _FakeTotpWebAppDriver(totp_secret=sec, two_factor_enabled=False, clock_fn=lambda: now[0])
            drv.registered_users["qa@example.com"] = "StrongPass!12345"

            with mock.patch("web_qa.totp.time.time", side_effect=lambda: now[0]):
                rep = BlackBoxWebQAFlow(
                    FlowConfig(
                        target_url="https://twofa-app.example.com/",
                        mode="setup_2fa",
                        setup_2fa=True,
                        verify_roundtrip=True,
                        auth_provider="email",
                        mail_source="none",
                        email="qa@example.com",
                        password="StrongPass!12345",
                        auto_register=False,
                        auto_onboarding=False,
                        pacing_scale=0.0,
                        sf_root=root,
                    ),
                    driver_factory=lambda **kw: drv,
                    sleep_fn=lambda dt: now.__setitem__(0, now[0] + dt),
                ).execute()

            self.assertEqual(rep["verdict"], "PASS", json.dumps(rep["steps"], indent=2))
            self.assertTrue(rep["summary"]["totp_2fa_enrolled"])
            self.assertTrue(rep["summary"]["totp_2fa_used"])
            self.assertTrue(rep["summary"]["roundtrip_verified"])
            self.assertTrue(drv.blur_applied and drv.blur_restored)
            # Setup and re-login must have used two strictly distinct TOTP counters
            self.assertEqual(len(drv.used_counters), 2)
            self.assertGreater(drv.used_counters[1], drv.used_counters[0])
            # Vault stored the enrolled secret
            stored = AccountVault(sf_root=root).get_latest_account("https://twofa-app.example.com", include_secrets=True)
            assert stored is not None
            self.assertEqual(stored.get("totp_secret"), sec)
            # Zero secret leakage in reports
            self.assertNotIn(sec, Path(rep["artifacts"]["report_json"]).read_text(encoding="utf-8"))
            self.assertNotIn(sec, Path(rep["artifacts"]["report_md"]).read_text(encoding="utf-8"))

    def test_cli_accounts_set_totp_and_list_redacted(self):
        import io
        from contextlib import redirect_stdout
        from unittest import mock
        import web_qa_flow

        with tempfile.TemporaryDirectory() as td:
            root = self._make_temp_sf_root(td)
            sec = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
            buf = io.StringIO()
            with mock.patch.object(web_qa_flow, "SF_ROOT", root), redirect_stdout(buf):
                rc1 = web_qa_flow.main(["accounts", "set-totp", "https://cli-2fa.example.com", "--email", "qa@example.com", "--totp-secret", sec])
                rc2 = web_qa_flow.main(["accounts", "list", "--url", "https://cli-2fa.example.com"])
                rc3 = web_qa_flow.main(["accounts", "set-totp", "https://cli-2fa.example.com", "--email", "qa@example.com", "--clear"])
            out = buf.getvalue()
            self.assertEqual((rc1, rc2, rc3), (0, 0, 0))
            self.assertIn("totp=yes", out)
            self.assertNotIn(sec, out)


if __name__ == "__main__":
    unittest.main()
