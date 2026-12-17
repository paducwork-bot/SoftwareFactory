#!/usr/bin/env python3
"""
SoftwareFactory Black-Box Chrome Web QA Flow CLI (`sf webqa`)
=============================================================
100% URL-first black-box Chrome QA workflow for project websites (e.g. OnlyDict,
https://trade.mexxai.com/, or any live/staging/localhost web app).

NEVER reads or pokes into `<SF_ROOT>/projects/*`. Discovers auth flows, forms,
Google OAuth buttons, OTP/email-verification screens, navigation, and interactive
surfaces purely from the live website URL via Chrome CDP.

Examples:
  # 1. Check Gmail CLI / IMAP / Chrome Gmail readiness
  python3 scripts/web_qa_flow.py gmail-status --check-chrome

  # 2. One-time Gmail sign-in on dedicated Chrome QA profile (enables Google OAuth & chrome-gmail)
  python3 scripts/web_qa_flow.py gmail-setup --profile web-qa

  # 3. Pure URL reconnaissance
  python3 scripts/web_qa_flow.py discover https://trade.mexxai.com/

  # 4. Auto-create a new account using Gmail plus-addressing & auto-fetch OTP/link from Gmail
  python3 scripts/web_qa_flow.py signup https://<site-url>/ --email-base paduc.work@gmail.com

  # 5. Auto-login via "Continue with Google" (Gmail OAuth) on Chrome + F5 reload + explore
  python3 scripts/web_qa_flow.py run https://<site-url>/ --via-google --verify-roundtrip

  # 6. Full E2E flow (discover -> auto-signup w/ Gmail OTP -> F5 reload -> safe explore -> roundtrip)
  python3 scripts/web_qa_flow.py run https://trade.mexxai.com/ --verify-roundtrip
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (
    str(SF_ROOT / "shared" / "libs" / "web-qa"),
    str(SF_ROOT / "scripts"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import chrome_profiles as cp  # noqa: E402
from web_qa import (  # noqa: E402
    AccountVault,
    BlackBoxBoundaryError,
    BlackBoxWebQAFlow,
    ChromeTabDriver,
    FlowConfig,
    GmailVerificationFetcher,
    inspect_chrome_profile_gmail_session,
    interactive_setup_chrome_gmail_session,
    parse_totp_config,
    redact_text,
    redaction_variants,
    resolve_default_qa_profile,
    validate_target_url,
)


def _parse_viewport(raw: str | None) -> tuple[int, int] | None:
    if not raw:
        return None
    s = raw.strip().lower().replace("*", "x")
    if "x" not in s:
        raise ValueError(f"Invalid --viewport {raw!r}; expected WIDTHxHEIGHT (e.g. 1440x900)")
    w_s, h_s = s.split("x", 1)
    w, h = int(w_s), int(h_s)
    if w < 320 or h < 320 or w > 3840 or h > 2160:
        raise ValueError(f"Viewport out of safe range (320..3840 x 320..2160): {w}x{h}")
    return (w, h)


def _add_common_run_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("url", help="Target website URL (http:// or https:// ONLY — never a project directory)")
    parser.add_argument(
        "--profile",
        default=None,
        help="Registered SoftwareFactory Chrome profile name (default: factory.yaml default_profile, currently 'shared')",
    )
    parser.add_argument(
        "--fresh-context",
        action="store_true",
        help="Run inside a clean isolated Chrome incognito context (zero cookie interference; disposed on exit)",
    )
    parser.add_argument(
        "--keep-open",
        action="store_true",
        help="Keep Chrome tab & window open after finishing so you can inspect or continue interacting",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="Pause and wait for human completion in Chrome if CAPTCHA, OTP/email verification, or Google 2FA appears",
    )
    parser.add_argument(
        "--interactive-timeout",
        type=float,
        default=180.0,
        help="Max seconds to wait in --interactive mode (default: 180)",
    )
    parser.add_argument(
        "--auth-provider",
        choices=("auto", "email", "google"),
        default="auto",
        help="Auth method: 'auto' (email/password or fallback to Google OAuth), 'email', or 'google' (Gmail OAuth)",
    )
    parser.add_argument(
        "--via-google",
        action="store_true",
        help="Shortcut for --auth-provider google (log in / sign up via 'Continue with Google' on Chrome)",
    )
    parser.add_argument(
        "--gmail-account",
        default=os.environ.get("SF_WEBQA_GMAIL_ACCOUNT"),
        help="Preferred Gmail address for Google Account Chooser & gmail-cli (e.g. paduc.work@gmail.com)",
    )
    parser.add_argument(
        "--mail-source",
        choices=("auto", "gmail-cli", "imap", "chrome-gmail", "none"),
        default="auto",
        help="Mailbox backend for auto-fetching OTP/verification links (default: auto)",
    )
    parser.add_argument(
        "--mail-timeout",
        type=float,
        default=90.0,
        help="Max seconds to poll Gmail for OTP / verification link (default: 90)",
    )
    parser.add_argument(
        "--no-gmail-alias",
        action="store_true",
        help="Do not auto-use connected Gmail plus-addressing for synthetic signups (use --email-domain instead)",
    )
    parser.add_argument("--email", default=os.environ.get("SF_WEBQA_EMAIL"), help="Explicit account email (or SF_WEBQA_EMAIL env)")
    parser.add_argument("--password", default=os.environ.get("SF_WEBQA_PASSWORD"), help="Explicit account password (or SF_WEBQA_PASSWORD env)")
    parser.add_argument(
        "--totp-secret",
        default=os.environ.get("SF_WEBQA_TOTP_SECRET"),
        help="Optional Base32 secret or otpauth://totp/... URI for offline 2FA code generation (or SF_WEBQA_TOTP_SECRET env; never logged)",
    )
    parser.add_argument(
        "--totp-trust-device",
        action="store_true",
        help="Check 'Trust this device' checkbox when submitting a TOTP 2FA code (default: unchecked)",
    )
    parser.add_argument("--username", default=None, help="Optional username override for signup/login")
    parser.add_argument("--display-name", default=None, help="Optional display name override for signup")
    parser.add_argument(
        "--email-base",
        default=os.environ.get("SF_WEBQA_EMAIL_BASE"),
        help="Base Gmail address for plus-addressing synthetic signups (e.g. user@gmail.com -> user+sfqa-...@gmail.com)",
    )
    parser.add_argument(
        "--email-domain",
        default="example.com",
        help="Fallback domain for synthetic emails when no Gmail alias is available (default: example.com)",
    )
    parser.add_argument(
        "--no-auto-onboarding",
        action="store_true",
        help="Disable automatic multi-step onboarding wizard completion after signup/login",
    )
    parser.add_argument("--onboarding-org", default=None, help="Optional workspace/company/brand name for onboarding forms")
    parser.add_argument("--onboarding-website", default=None, help="Optional website URL for onboarding forms")
    parser.add_argument("--onboarding-role", default=None, help="Optional job title/role for onboarding forms")
    parser.add_argument("--viewport", default=None, help="Optional viewport override WIDTHxHEIGHT (e.g. 1440x900)")
    parser.add_argument("--out-dir", default=None, help="Optional custom output directory on WD_BLACK (never inside projects/)")
    parser.add_argument("--pacing-scale", type=float, default=0.45, help="Action pacing scale factor (default: 0.45)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print full JSON report to stdout")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="web_qa_flow.py",
        description="SoftwareFactory 100% URL-first Black-Box Chrome Web QA Flow (discover, signup+OTP, Google OAuth, login, explore).",
    )
    sub = p.add_subparsers(dest="command", required=True)

    # 1. discover
    p_disc = sub.add_parser("discover", help="Pure URL reconnaissance: map auth triggers, forms, OAuth/CAPTCHA, and nav routes")
    _add_common_run_args(p_disc)

    # 2. signup
    p_sign = sub.add_parser("signup", help="Auto-create a test account via live UI (+ auto-fetch OTP/link from Gmail)")
    _add_common_run_args(p_sign)

    # 3. login
    p_login = sub.add_parser("login", help="Reuse Chrome session or auto-login (Email/Password + TOTP 2FA or --via-google) + F5 reload check")
    _add_common_run_args(p_login)
    p_login.add_argument("--auto-register", action="store_true", help="Automatically sign up a new test account if none saved")
    p_login.add_argument("--force-login", action="store_true", help="Force fresh login flow even if profile looks logged in")
    p_login.add_argument("--setup-2fa", action="store_true", help="After logging in, automatically enroll TOTP 2FA and save secret into the 0600 vault")
    p_login.add_argument("--setup-2fa-url", default=None, help="Optional same-origin security/2FA page path or URL (e.g. /settings/security)")

    # 3b. setup-2fa
    p_2fa = sub.add_parser("setup-2fa", help="Log in (or reuse session), enroll TOTP 2FA via live UI, and save secret into 0600 vault")
    _add_common_run_args(p_2fa)
    p_2fa.add_argument("--auto-register", action="store_true", help="Automatically sign up a new test account if none saved")
    p_2fa.add_argument("--force-login", action="store_true", help="Force fresh login flow even if profile looks logged in")
    p_2fa.add_argument("--setup-2fa-url", default=None, help="Optional same-origin security/2FA page path or URL (e.g. /settings/security)")
    p_2fa.add_argument("--verify-roundtrip", action="store_true", help="After enabling 2FA, logout and verify re-login using email + password + TOTP")

    # 4. explore
    p_exp = sub.add_parser("explore", help="Run safe autonomous UI exploration and/or declarative black-box scenario steps")
    _add_common_run_args(p_exp)
    p_exp.add_argument("--max-pages", type=int, default=6, help="Max same-origin pages to visit (default: 6)")
    p_exp.add_argument("--max-actions", type=int, default=3, help="Max safe UI actions per page (default: 3)")
    p_exp.add_argument("--search-query", default=None, help="Optional harmless search probe string")
    p_exp.add_argument("--scenario", default=None, help="Optional black-box scenario JSON file path (outside projects/)")

    # 5. run (full flow)
    p_run = sub.add_parser("run", help="Full E2E black-box flow: discover -> signup/login (+Google OAuth/Gmail OTP) -> F5 -> explore -> report")
    _add_common_run_args(p_run)
    p_run.add_argument("--signup-new", action="store_true", help="Always register a brand-new test account first (with Gmail OTP auto-fetch)")
    p_run.add_argument("--no-auto-register", action="store_true", help="Do not auto-register if no saved account exists")
    p_run.add_argument("--force-login", action="store_true", help="Force login even if Chrome profile appears logged in")
    p_run.add_argument("--setup-2fa", action="store_true", help="Enroll TOTP 2FA after login and save secret into 0600 vault")
    p_run.add_argument("--setup-2fa-url", default=None, help="Optional same-origin security/2FA page path or URL (e.g. /settings/security)")
    p_run.add_argument("--verify-roundtrip", action="store_true", help="Verify logout -> unauthenticated -> re-login roundtrip")
    p_run.add_argument("--max-pages", type=int, default=6, help="Max same-origin pages to explore (default: 6)")
    p_run.add_argument("--max-actions", type=int, default=3, help="Max safe UI actions per page (default: 3)")
    p_run.add_argument("--search-query", default=None, help="Optional harmless search probe string")
    p_run.add_argument("--scenario", default=None, help="Optional black-box scenario JSON file path (outside projects/)")

    # 6. Gmail / Mail helpers
    p_gstat = sub.add_parser("gmail-status", help="Check Gmail CLI, IMAP, and Chrome profile Gmail sign-in readiness")
    p_gstat.add_argument("--profile", default=None, help="Chrome profile to inspect (default: factory.yaml default_profile)")
    p_gstat.add_argument("--gmail-account", default=os.environ.get("SF_WEBQA_GMAIL_ACCOUNT"))
    p_gstat.add_argument("--check-chrome", action="store_true", help="Open Chrome briefly to verify active Gmail web session in the profile")
    p_gstat.add_argument("--json", action="store_true", dest="as_json")

    p_gsetup = sub.add_parser("gmail-setup", help="One-time guided Gmail sign-in on Chrome QA profile (enables Google OAuth & chrome-gmail)")
    p_gsetup.add_argument("--profile", default=None, help="Chrome profile to sign into Gmail (default: factory.yaml default_profile)")
    p_gsetup.add_argument("--timeout", type=float, default=240.0, help="Max seconds to wait for manual Google sign-in (default: 240)")
    p_gsetup.add_argument("--json", action="store_true", dest="as_json")

    p_mcheck = sub.add_parser("mail-check", help="Test fetching & extracting latest OTP code / verification link from Gmail")
    p_mcheck.add_argument("--to", default=None, help="Recipient email to search (defaults to connected Gmail address)")
    p_mcheck.add_argument("--site", default="", help="Optional target site hostname hint (e.g. onlydict.com)")
    p_mcheck.add_argument("--mail-source", choices=("auto", "gmail-cli", "imap", "chrome-gmail"), default="auto")
    p_mcheck.add_argument("--gmail-account", default=os.environ.get("SF_WEBQA_GMAIL_ACCOUNT"))
    p_mcheck.add_argument("--profile", default=None, help="Chrome profile (only needed for --mail-source chrome-gmail)")
    p_mcheck.add_argument("--since-minutes", type=float, default=60.0, help="Only match emails received within last N minutes (default: 60)")
    p_mcheck.add_argument("--timeout", type=float, default=10.0, help="Max poll seconds (default: 10)")
    p_mcheck.add_argument("--json", action="store_true", dest="as_json")

    # 7. accounts vault management
    p_acc = sub.add_parser("accounts", help="Inspect or clear locally stored synthetic QA test accounts (redacted)")
    acc_sub = p_acc.add_subparsers(dest="acc_cmd", required=True)
    p_acc_list = acc_sub.add_parser("list", help="List saved QA accounts (passwords redacted)")
    p_acc_list.add_argument("--url", default=None, help="Optional filter by website URL/origin")
    p_acc_list.add_argument("--json", action="store_true", dest="as_json")

    p_acc_clear = acc_sub.add_parser("clear", help="Clear saved QA accounts for an origin")
    p_acc_clear.add_argument("url", help="Target website URL/origin to clear")

    p_acc_totp = acc_sub.add_parser("set-totp", help="Save or clear a TOTP secret/URI for a QA account in the 0600 vault")
    p_acc_totp.add_argument("url", help="Target website URL/origin")
    p_acc_totp.add_argument("--email", required=True, help="Account email address")
    p_acc_totp.add_argument(
        "--totp-secret",
        default=os.environ.get("SF_WEBQA_TOTP_SECRET"),
        help="Base32 secret or otpauth://totp/... URI (or SF_WEBQA_TOTP_SECRET env)",
    )
    p_acc_totp.add_argument("--clear", action="store_true", help="Remove the stored TOTP secret for this account")

    # 8. init-profile helper
    p_init = sub.add_parser("init-profile", help="Create dedicated 'web-qa' Chrome profile on WD_BLACK (recommended)")
    p_init.add_argument("--name", default="web-qa", help="Profile name (default: web-qa)")
    p_init.add_argument("--json", action="store_true", dest="as_json")

    return p


def _print_human_summary(report: dict[str, Any]) -> None:
    verdict = report.get("verdict", "UNKNOWN")
    summary = report.get("summary") or {}
    artifacts = report.get("artifacts") or {}
    print("")
    print(f"=== SoftwareFactory Black-Box Chrome Web QA [{verdict}] ===")
    print(f"  Target URL      : {report.get('target_url')}")
    print(f"  Mode            : {report.get('mode')} | Profile: {report.get('chrome_profile')} (fresh_context={report.get('fresh_context')})")
    print(f"  Boundary Guard  : URL-only (project_files_accessed=0)")
    print(f"  Auth Transition : {summary.get('initial_auth_state')} -> {summary.get('final_auth_state')}")
    if summary.get("account_email"):
        print(f"  Test Account    : {summary.get('account_email')} (saved in shared/credentials/web-qa-accounts.json)")
    if summary.get("reload_persisted") is not None:
        print(f"  Reload Persisted: {summary.get('reload_persisted')}")
    if (
        summary.get("totp_2fa_used")
        or summary.get("totp_2fa_enrolled")
        or summary.get("totp_setup_status") not in (None, "", "not_requested")
    ):
        print(
            f"  2FA (TOTP)      : used={summary.get('totp_2fa_used', False)}, "
            f"enrolled={summary.get('totp_2fa_enrolled', False)}, "
            f"setup={summary.get('totp_setup_status', 'not_requested')}"
        )
    if summary.get("pages_explored") or summary.get("actions_executed"):
        print(f"  Explored        : {summary.get('pages_explored', 0)} pages, {summary.get('actions_executed', 0)} actions")
    print(
        f"  Runtime Errors  : console={summary.get('console_errors', 0)}, "
        f"js_exceptions={summary.get('page_exceptions', 0)}, http>=400={summary.get('network_errors', 0)}"
    )
    blockers = report.get("blockers") or []
    if blockers:
        print("  Blockers        :")
        for b in blockers:
            print(f"    - [{b.get('code')}] {b.get('message')}")
    print(f"  Report (MD)     : {artifacts.get('report_md')}")
    print(f"  Report (JSON)   : {artifacts.get('report_json')}")
    if artifacts.get("blueprint_json"):
        print(f"  Blueprint       : {artifacts.get('blueprint_json')}")
    print("")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "accounts":
        vault = AccountVault(sf_root=SF_ROOT)
        if args.acc_cmd == "list":
            origin = validate_target_url(args.url)[1] if args.url else None
            rows = vault.list_accounts(origin, include_secrets=False)
            if args.as_json:
                print(json.dumps(rows, indent=2, ensure_ascii=False))
            else:
                if not rows:
                    print("No synthetic QA accounts saved yet.")
                for r in rows:
                    totp_tag = " | totp=yes" if r.get("has_totp") else ""
                    print(
                        f"- {r.get('origin')} | {r.get('email')} | status={r.get('status')}{totp_tag} "
                        f"| created={r.get('created_at')} | verified={r.get('last_verified_at') or '-'}"
                    )
            return 0
        if args.acc_cmd == "clear":
            _, origin, _ = validate_target_url(args.url)
            removed = vault.clear_origin(origin)
            print(f"Cleared {removed} saved QA account(s) for {origin}.")
            return 0
        if args.acc_cmd == "set-totp":
            _, origin, _ = validate_target_url(args.url)
            if args.clear:
                changed = vault.update_totp(origin, args.email, None)
                print(f"{'Cleared' if changed else 'No matching account found to clear'} TOTP secret for {args.email} on {origin}.")
                return 0 if changed else 1
            raw_sec = str(args.totp_secret or "").strip()
            if not raw_sec:
                print("ERROR: Pass --totp-secret or set SF_WEBQA_TOTP_SECRET (or pass --clear).", file=sys.stderr)
                return 2
            try:
                cfg_t = parse_totp_config(raw_sec)
            except ValueError as exc:
                print(f"ERROR: {exc}", file=sys.stderr)
                return 2
            stored = cfg_t.secret if (cfg_t.digits == 6 and cfg_t.period == 30 and cfg_t.algorithm == "SHA1") else raw_sec
            vault.update_totp(
                origin,
                args.email,
                stored,
                totp_digits=cfg_t.digits,
                totp_period=cfg_t.period,
                totp_algorithm=cfg_t.algorithm,
                create_if_missing=True,
            )
            print(f"Saved TOTP secret for {args.email} on {origin} ({cfg_t.algorithm}/{cfg_t.period}s, digits={cfg_t.digits}; value redacted).")
            return 0

    if args.command == "init-profile":
        manifest = cp.parse_chrome_profiles_manifest(SF_ROOT)
        name = args.name.strip()
        if name in (manifest.get("profiles") or {}):
            info = manifest["profiles"][name]
            payload = {"status": "already_exists", "profile": name, "debug_port": info.get("debug_port")}
            if args.as_json:
                print(json.dumps(payload, indent=2))
            else:
                print(f"Chrome QA profile '{name}' already registered (port {info.get('debug_port')}).")
            return 0
        res = cp.create_profile(
            SF_ROOT,
            name=name,
            description="Dedicated black-box Web QA & test-account Chrome profile (isolated from personal sessions)",
            start_url="about:blank",
        )
        if args.as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(
                f"Created dedicated Chrome QA profile '{name}' at {res.get('path')} "
                f"(port {res.get('debug_port')}, --use-mock-keychain)."
            )
        return 0

    if args.command == "gmail-status":
        fetcher = GmailVerificationFetcher(
            gmail_account=args.gmail_account,
            sf_root=SF_ROOT,
        )
        caps = fetcher.get_capabilities()
        prof = resolve_default_qa_profile(SF_ROOT, args.profile)
        caps["selected_chrome_profile"] = prof
        if args.check_chrome:
            try:
                caps["chrome_session"] = inspect_chrome_profile_gmail_session(profile=prof, sf_root=SF_ROOT)
            except Exception as exc:
                caps["chrome_session"] = {"signed_in": False, "profile": prof, "error": str(exc)}
        if args.as_json:
            print(json.dumps(caps, indent=2, ensure_ascii=False))
        else:
            print("=== SoftwareFactory Web QA Gmail Status ===")
            print(f"  Default Email Base  : {caps.get('default_email_base') or '(none — pass --email-base or run gmail-setup)'}")
            gcli = caps.get("gmail_cli") or {}
            print(f"  Tier 1 (gmail-cli)  : {'READY (' + gcli.get('email', '') + ')' if gcli.get('available') else 'not available in this shell'}")
            imap = caps.get("imap") or {}
            print(f"  Tier 2 (IMAP SSL)   : {'CONFIGURED (' + imap.get('email', '') + ')' if imap.get('configured') else 'not configured'}")
            print(f"  Tier 3 (chrome)     : profile={prof}")
            if "chrome_session" in caps:
                cs = caps["chrome_session"]
                if cs.get("signed_in"):
                    print(f"  Chrome Gmail Session: SIGNED IN ({cs.get('email') or 'active'})")
                else:
                    print(f"  Chrome Gmail Session: NOT SIGNED IN ({cs.get('error') or 'run: sf webqa gmail-setup --profile ' + prof})")
        return 0

    if args.command == "gmail-setup":
        log_fn = None if args.as_json else (lambda line: print(line, file=sys.stderr))
        res = interactive_setup_chrome_gmail_session(
            profile=args.profile,
            sf_root=SF_ROOT,
            timeout=float(args.timeout),
            log_fn=log_fn,
        )
        if args.as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            if res.get("signed_in"):
                print(
                    f"Gmail session ready on Chrome profile '{res.get('profile')}' "
                    f"({res.get('email') or 'signed in'}). Google OAuth & chrome-gmail are now enabled."
                )
            else:
                print(f"Gmail sign-in did not complete on Chrome profile '{res.get('profile')}'.", file=sys.stderr)
        return 0 if res.get("signed_in") else 3

    if args.command == "mail-check":
        log_fn = None if args.as_json else (lambda line: print(line, file=sys.stderr))
        fetcher = GmailVerificationFetcher(
            mail_source=args.mail_source,
            gmail_account=args.gmail_account,
            sf_root=SF_ROOT,
            log_fn=log_fn,
        )
        recip = (args.to or "").strip() or fetcher.resolve_default_email_base()
        since_epoch = time.time() - max(1.0, float(args.since_minutes)) * 60.0
        if args.mail_source == "chrome-gmail":
            prof = resolve_default_qa_profile(SF_ROOT, args.profile)
            with ChromeTabDriver(profile=prof, sf_root=SF_ROOT, fresh_context=False, keep_open=False) as drv:
                art = fetcher.wait_for_verification_email(
                    recipient_email=recip,
                    site_host=args.site,
                    since_epoch=since_epoch,
                    timeout=float(args.timeout),
                    poll_interval=3.0,
                    driver=drv,
                )
        else:
            art = fetcher.wait_for_verification_email(
                recipient_email=recip,
                site_host=args.site,
                since_epoch=since_epoch,
                timeout=float(args.timeout),
                poll_interval=3.0,
            )
        safe = art.to_safe_dict()
        if args.as_json:
            print(json.dumps(safe, indent=2, ensure_ascii=False))
        else:
            if art.found:
                print(f"Found verification email via {art.source}:")
                print(f"  Subject  : {art.subject}")
                print(f"  From     : {art.sender}")
                print(f"  To       : {art.recipient}")
                print(f"  OTP Found: {bool(art.otp_code)} (len={len(art.otp_code)})")
                print(f"  Link     : {safe.get('verify_url_sanitized') or '(none)'}")
            else:
                print(f"No verification email found: {art.error}")
        return 0 if art.found else 1

    # Flow commands: discover | signup | login | setup-2fa | explore | run
    mode = {"run": "full", "setup-2fa": "setup_2fa"}.get(args.command, args.command)
    auth_provider = "google" if getattr(args, "via_google", False) else getattr(args, "auth_provider", "auto")
    try:
        viewport = _parse_viewport(getattr(args, "viewport", None))
        cfg = FlowConfig(
            target_url=args.url,
            mode=mode,
            profile=args.profile,
            fresh_context=bool(args.fresh_context),
            keep_open=bool(args.keep_open),
            interactive=bool(args.interactive),
            interactive_timeout=float(args.interactive_timeout),
            email=args.email,
            password=args.password,
            totp_secret=getattr(args, "totp_secret", None),
            totp_trust_device=bool(getattr(args, "totp_trust_device", False)),
            setup_2fa=bool(getattr(args, "setup_2fa", False) or mode == "setup_2fa"),
            setup_2fa_url=getattr(args, "setup_2fa_url", None),
            username=args.username,
            display_name=args.display_name,
            email_base=args.email_base,
            email_domain=args.email_domain,
            auth_provider=auth_provider,
            gmail_account=getattr(args, "gmail_account", None),
            mail_source=getattr(args, "mail_source", "auto"),
            mail_timeout=float(getattr(args, "mail_timeout", 90.0)),
            use_gmail_alias=not bool(getattr(args, "no_gmail_alias", False)),
            auto_register=(
                bool(getattr(args, "auto_register", False))
                if mode in ("login", "setup_2fa")
                else (not bool(getattr(args, "no_auto_register", False)))
            ),
            auto_onboarding=not bool(getattr(args, "no_auto_onboarding", False)),
            onboarding_profile={
                k: v
                for k, v in {
                    "org_name": getattr(args, "onboarding_org", None),
                    "website_url": getattr(args, "onboarding_website", None),
                    "role": getattr(args, "onboarding_role", None),
                }.items()
                if v
            } or None,
            signup_new=bool(getattr(args, "signup_new", False)),
            force_login=bool(getattr(args, "force_login", False)),
            verify_roundtrip=bool(getattr(args, "verify_roundtrip", False)),
            max_pages=int(getattr(args, "max_pages", 6)),
            max_actions_per_page=int(getattr(args, "max_actions", 3)),
            search_query=getattr(args, "search_query", None),
            scenario_path=getattr(args, "scenario", None),
            out_dir=args.out_dir,
            viewport=viewport,
            pacing_scale=float(args.pacing_scale),
            sf_root=SF_ROOT,
        )
        log_fn = None if args.as_json else (lambda line: print(line, file=sys.stderr))
        flow = BlackBoxWebQAFlow(cfg, log_fn=log_fn)
        report = flow.execute()
    except (BlackBoxBoundaryError, ValueError) as exc:
        secrets_mask = [s for s in (getattr(args, "password", None),) if s] + redaction_variants(getattr(args, "totp_secret", None))
        safe_err = redact_text(str(exc), secrets_mask)
        err_payload = {"verdict": "FAIL", "error": safe_err}
        if getattr(args, "as_json", False):
            print(json.dumps(err_payload, indent=2, ensure_ascii=False))
        else:
            print(f"ERROR: {safe_err}", file=sys.stderr)
        return 2

    if args.as_json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        _print_human_summary(report)

    verdict = report.get("verdict")
    if verdict == "FAIL":
        return 1
    if verdict == "BLOCKED":
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
