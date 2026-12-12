#!/usr/bin/env python3
"""
Google / Gmail OAuth Sign-In Automation & Chrome Profile Gmail Session Manager
==============================================================================
Handles real-world "Sign in with Google" / "Đăng nhập bằng Google" flows in Chrome:
  - Supports BOTH popup windows (`window.open("https://accounts.google.com/...")`)
    AND same-tab redirects!
  - Automatically drives Google Account Chooser (matching `--gmail-account` or first
    signed-in account) and OAuth Consent ("Continue" / "Tiếp tục" / "Allow").
  - NEVER attempts to bypass Google anti-bot, CAPTCHA, Passkey, or 2FA challenges:
    if the Chrome profile is not yet signed into Google, pauses cleanly in
    `--interactive` mode or returns `BLOCKED: needs_google_profile_signin` with the
    one-time `sf webqa gmail-setup` command.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

from .cdp_driver import ChromeTabDriver, resolve_default_qa_profile
from .mail_verifier import save_mail_config

# Read-only DOM inspector strictly for accounts.google.com OAuth screens
INSPECT_GOOGLE_AUTH_JS = r"""
(() => {
  const url = window.location.href || '';
  const host = (window.location.hostname || '').toLowerCase();
  const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim();

  function isVisible(el) {
    if (!el || el.nodeType !== 1 || el.hidden) return false;
    const st = window.getComputedStyle(el);
    if (!st || st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') === 0) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }

  if (!host.includes('accounts.google.com')) {
    return { on_google: false, url, screen: 'off_google' };
  }

  // 1. Account chooser rows ([data-email] or [data-identifier])
  const accounts = [];
  const seenEmails = new Set();
  for (const el of Array.from(document.querySelectorAll('[data-email], [data-identifier]')).filter(isVisible)) {
    const email = norm(el.getAttribute('data-email') || el.getAttribute('data-identifier') || '');
    if (!email || !email.includes('@') || seenEmails.has(email.toLowerCase())) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 40 || r.height < 20) continue;
    seenEmails.add(email.toLowerCase());
    const text = norm(el.innerText || el.textContent || '');
    const signedOut = /signed\s*out|đã\s*đăng\s*xuất/i.test(text);
    accounts.push({
      email,
      signed_out: signedOut,
      text: text.slice(0, 120),
      x: r.left + r.width / 2,
      y: r.top + r.height / 2,
    });
  }

  // 2. OAuth Consent / Continue / Allow buttons
  const RE_CONSENT = /^(continue|allow|confirm|accept|yes|next|tiếp\s*tục|cho\s*phép|xác\s*nhận|đồng\s*ý)$/i;
  const consentButtons = [];
  for (const btn of Array.from(document.querySelectorAll('#submit_approve_access, button, [role="button"]')).filter(isVisible)) {
    if (btn.disabled || btn.getAttribute('aria-disabled') === 'true') continue;
    const text = norm(btn.innerText || btn.textContent || btn.getAttribute('aria-label') || '');
    if (!text) continue;
    if (btn.id === 'submit_approve_access' || RE_CONSENT.test(text)) {
      const r = btn.getBoundingClientRect();
      consentButtons.push({
        text: text.slice(0, 60),
        is_approve_id: btn.id === 'submit_approve_access',
        x: r.left + r.width / 2,
        y: r.top + r.height / 2,
      });
    }
  }
  consentButtons.sort((a, b) => Number(b.is_approve_id) - Number(a.is_approve_id));

  // 3. Sign-in / Password / 2FA / CAPTCHA walls
  const hasEmailInput = Boolean(Array.from(document.querySelectorAll('input[type="email"], input#identifierId')).some(isVisible));
  const hasPasswordInput = Boolean(Array.from(document.querySelectorAll('input[type="password"]')).some(isVisible));
  const bodyText = norm(document.body ? (document.body.innerText || '') : '').slice(0, 1200);
  const hasChallenge =
    /2-step\s*verification|xác\s*minh\s*2\s*bước|passkey|verify\s*it'?s\s*you|xác\s*minh\s*danh\s*tính|captcha|couldn'?t\s*sign\s*you\s*in/i.test(bodyText) ||
    Boolean(document.querySelector('iframe[src*="recaptcha"], img#captchaimg'));

  let screen = 'unknown';
  if (hasChallenge) {
    screen = 'challenge_or_2fa';
  } else if (hasPasswordInput) {
    screen = 'password_required';
  } else if (accounts.length > 0 && !hasEmailInput) {
    screen = 'account_chooser';
  } else if (consentButtons.length > 0 && !hasEmailInput) {
    screen = 'consent_screen';
  } else if (hasEmailInput) {
    screen = 'email_signin_required';
  }

  return {
    on_google: true,
    url,
    screen,
    accounts,
    consent_buttons: consentButtons.slice(0, 5),
    has_email_input: hasEmailInput,
    has_password_input: hasPasswordInput,
    has_challenge: hasChallenge,
  };
})()
"""

# Read-only JS to check whether a Chrome profile has an active Google/Gmail session
INSPECT_CHROME_GMAIL_SESSION_JS = r"""
(() => {
  const url = window.location.href || '';
  const host = (window.location.hostname || '').toLowerCase();
  const title = document.title || '';
  if (host.includes('accounts.google.com')) {
    const rows = Array.from(document.querySelectorAll('[data-email], [data-identifier]'))
      .map((el) => (el.getAttribute('data-email') || el.getAttribute('data-identifier') || '').trim())
      .filter((e) => e.includes('@'));
    return { signed_in: false, url, title, email: '', available_accounts: Array.from(new Set(rows)) };
  }
  if (host.includes('mail.google.com')) {
    // Gmail title usually contains "- user@gmail.com - Gmail" or aria-label on Google Account button
    let email = '';
    const mTitle = title.match(/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/);
    if (mTitle) email = mTitle[0];
    if (!email) {
      const acctBtn = document.querySelector('a[aria-label*="@"], button[aria-label*="@"]');
      if (acctBtn) {
        const mAria = (acctBtn.getAttribute('aria-label') || '').match(/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/);
        if (mAria) email = mAria[0];
      }
    }
    return { signed_in: true, url, title, email };
  }
  return { signed_in: false, url, title, email: '' };
})()
"""


def _pick_google_account(accounts: list[dict[str, Any]], preferred_email: str | None) -> dict[str, Any] | None:
    if not accounts:
        return None
    signed_in_only = [a for a in accounts if not a.get("signed_out")]
    pool = signed_in_only or accounts
    if preferred_email:
        pref = preferred_email.strip().lower()
        for a in pool:
            if str(a.get("email") or "").strip().lower() == pref:
                return a
        # Also match base Gmail address if preferred_email is plus-addressed
        if "@" in pref:
            loc, _, dom = pref.partition("@")
            base = f"{loc.split('+', 1)[0]}@{dom}"
            for a in pool:
                if str(a.get("email") or "").strip().lower() == base:
                    return a
    return pool[0]


def _drive_google_tab(
    tab: Any,
    *,
    preferred_email: str | None,
    interactive: bool,
    interactive_timeout: float,
    sleep_fn: Callable[[float], None],
    log_fn: Callable[[str], None],
    is_popup: bool,
    target_origin: str,
) -> dict[str, Any]:
    """Drive Google Account Chooser & Consent steps on `accounts.google.com`."""
    chosen_email = ""
    for _step in range(8):
        try:
            state = tab.eval_js(INSPECT_GOOGLE_AUTH_JS)
        except Exception:
            # Popup often closes itself immediately upon completing OAuth consent!
            return {"status": "completed", "chosen_email": chosen_email, "detail": "Google OAuth tab closed/redirected."}

        if not isinstance(state, dict) or not state.get("on_google"):
            cur_url = str((state or {}).get("url") or "")
            if cur_url.startswith(target_origin):
                return {"status": "completed", "chosen_email": chosen_email, "detail": f"Redirected back to {cur_url}"}
            sleep_fn(0.7)
            continue

        screen = str(state.get("screen") or "unknown")
        if screen == "account_chooser":
            acct = _pick_google_account(state.get("accounts") or [], preferred_email)
            if not acct:
                screen = "email_signin_required"
            else:
                chosen_email = str(acct.get("email") or "")
                if acct.get("signed_out") and not interactive:
                    return {
                        "status": "needs_google_profile_signin",
                        "chosen_email": chosen_email,
                        "detail": f"Google account {chosen_email} is signed out in this Chrome profile.",
                    }
                log_fn(f"[google-oauth] Selecting Google account: {chosen_email}")
                tab.click_at(acct["x"], acct["y"])
                sleep_fn(1.4)
                continue

        if screen == "consent_screen":
            btns = state.get("consent_buttons") or []
            if btns:
                btn = btns[0]
                log_fn(f"[google-oauth] Approving Google OAuth consent ({btn.get('text')!r})")
                tab.click_at(btn["x"], btn["y"])
                sleep_fn(1.5)
                continue

        if screen in ("email_signin_required", "password_required", "challenge_or_2fa"):
            if not interactive:
                return {
                    "status": "needs_google_profile_signin",
                    "chosen_email": chosen_email,
                    "detail": (
                        f"Google OAuth hit '{screen}' — this Chrome profile is not signed into Google yet "
                        "(never bypasses Google login/2FA). Sign in once with `sf webqa gmail-setup` or pass --interactive."
                    ),
                }
            log_fn(
                f"[INTERACTIVE GATE: GOOGLE_SIGNIN] Google screen '{screen}' requires manual sign-in in Chrome. "
                f"Complete sign-in in the open Chrome window (waiting up to {int(interactive_timeout)}s)..."
            )
            deadline = time.monotonic() + max(10.0, float(interactive_timeout))
            while time.monotonic() < deadline:
                sleep_fn(2.0)
                try:
                    cur = tab.eval_js(INSPECT_GOOGLE_AUTH_JS)
                except Exception:
                    return {"status": "completed", "chosen_email": chosen_email, "detail": "Google OAuth popup completed interactively."}
                if not isinstance(cur, dict) or not cur.get("on_google"):
                    return {"status": "completed", "chosen_email": chosen_email, "detail": "Google OAuth redirected back interactively."}
                if cur.get("screen") in ("account_chooser", "consent_screen"):
                    break
            else:
                return {
                    "status": "timeout",
                    "chosen_email": chosen_email,
                    "detail": "Timed out waiting for manual Google sign-in in Chrome.",
                }
            continue

        # Unknown / transitional spinner on Google
        sleep_fn(0.9)

    return {"status": "completed", "chosen_email": chosen_email, "detail": "Finished Google OAuth transition steps."}


def execute_google_oauth_login(
    driver: Any,
    *,
    oauth_trigger: dict[str, Any],
    target_origin: str,
    gmail_account: str | None = None,
    interactive: bool = False,
    interactive_timeout: float = 180.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    log_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """
    Click a discovered Google OAuth button/iframe on the target site and complete
    the Google Account Chooser / Consent flow across either a popup or same-tab redirect.
    """
    log = log_fn or (lambda _: None)
    before_ids = {str(t.get("id") or "") for t in (driver.list_targets() if hasattr(driver, "list_targets") else [])}

    before_url = driver.get_current_url() if hasattr(driver, "get_current_url") else ""
    click_res = driver.click_selector(oauth_trigger["selector"])
    if not click_res.get("ok") and not oauth_trigger.get("href"):
        return {"status": "failed", "detail": f"Could not click Google OAuth trigger {oauth_trigger.get('selector')!r}"}

    # Wait up to 9s to detect popup target OR same-tab redirect to accounts.google.com
    popup_target_id: str | None = None
    same_tab_google = False
    fallback_tried = False
    t_click = time.monotonic()
    deadline = t_click + 9.0
    while time.monotonic() < deadline:
        sleep_fn(0.5)
        cur_url = driver.get_current_url() if hasattr(driver, "get_current_url") else ""
        if "accounts.google.com" in cur_url.lower():
            same_tab_google = True
            break
        if hasattr(driver, "list_targets"):
            for t in driver.list_targets():
                tid = str(t.get("id") or "")
                turl = str(t.get("url") or "").lower()
                if tid and tid not in before_ids and ("accounts.google.com" in turl or "oauth" in turl):
                    popup_target_id = tid
                    break
            if popup_target_id:
                break
        # If click didn't trigger navigation/popup within 2s, follow href directly (or JS click fallback)
        if not fallback_tried and (time.monotonic() - t_click) >= 2.0 and cur_url == before_url:
            fallback_tried = True
            href = str(oauth_trigger.get("href") or "").strip()
            if href and not href.startswith("#") and not href.lower().startswith("javascript:"):
                oauth_url = urljoin(target_origin, href)
                log(f"[google-oauth] Following OAuth href directly: {oauth_url}")
                try:
                    driver.goto(oauth_url, settle_ms=800)
                except Exception:
                    pass
            elif hasattr(driver, "eval_js"):
                try:
                    import json as _json
                    driver.eval_js(f"document.querySelector({_json.dumps(oauth_trigger['selector'])})?.click()")
                except Exception:
                    pass

    if popup_target_id and hasattr(driver, "attach_existing_target"):
        log(f"[google-oauth] Detected Google OAuth popup target {popup_target_id[:10]}")
        try:
            with driver.attach_existing_target(popup_target_id) as popup_tab:
                popup_tab.wait_ready(timeout=10.0)
                res = _drive_google_tab(
                    popup_tab,
                    preferred_email=gmail_account,
                    interactive=interactive,
                    interactive_timeout=interactive_timeout,
                    sleep_fn=sleep_fn,
                    log_fn=log,
                    is_popup=True,
                    target_origin=target_origin,
                )
        except Exception as exc:
            res = {"status": "completed", "chosen_email": gmail_account or "", "detail": f"Popup closed ({exc})"}

        if hasattr(driver, "bring_to_front"):
            driver.bring_to_front()
        sleep_fn(1.5)
        driver.wait_settled(idle_ms=1000, max_wait=8.0)
        return res

    if same_tab_google:
        log("[google-oauth] Detected same-tab redirect to accounts.google.com")
        res = _drive_google_tab(
            driver,
            preferred_email=gmail_account,
            interactive=interactive,
            interactive_timeout=interactive_timeout,
            sleep_fn=sleep_fn,
            log_fn=log,
            is_popup=False,
            target_origin=target_origin,
        )
        sleep_fn(1.5)
        driver.wait_settled(idle_ms=1000, max_wait=8.0)
        return res

    # Some apps complete One-Tap or silent redirect within <1s without showing accounts.google.com
    driver.wait_settled(idle_ms=1000, max_wait=6.0)
    return {
        "status": "completed",
        "chosen_email": gmail_account or "",
        "detail": f"Clicked Google OAuth trigger; current URL is {driver.get_current_url() if hasattr(driver, 'get_current_url') else ''}",
    }


def inspect_chrome_profile_gmail_session(
    *,
    profile: str | None = None,
    sf_root: Path | None = None,
) -> dict[str, Any]:
    """Open Chrome profile briefly to mail.google.com (read-only) to verify whether Gmail is signed in."""
    prof = resolve_default_qa_profile(sf_root, profile)
    with ChromeTabDriver(profile=prof, sf_root=sf_root, fresh_context=False, keep_open=False) as drv:
        drv.goto("https://mail.google.com/mail/u/0/", timeout=25.0, settle_ms=1200)
        info = drv.eval_js(INSPECT_CHROME_GMAIL_SESSION_JS)
        if not isinstance(info, dict):
            info = {"signed_in": False, "email": ""}
        info["profile"] = prof
        return info


def interactive_setup_chrome_gmail_session(
    *,
    profile: str | None = None,
    sf_root: Path | None = None,
    timeout: float = 240.0,
    log_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """
    One-time guided Gmail sign-in on a SoftwareFactory Chrome profile (`web-qa` by default).
    Keeps Chrome open for the user to sign in manually, detects completion, saves the email
    as default `email_base` in `shared/credentials/web-qa-mail.json` (0600), and flushes cookies cleanly.
    """
    log = log_fn or (lambda _: None)
    prof = resolve_default_qa_profile(sf_root, profile)
    with ChromeTabDriver(profile=prof, sf_root=sf_root, fresh_context=False, keep_open=False) as drv:
        drv.goto("https://mail.google.com/mail/u/0/", timeout=25.0, settle_ms=1200)
        info = drv.eval_js(INSPECT_CHROME_GMAIL_SESSION_JS)
        if not isinstance(info, dict):
            info = {"signed_in": False, "email": ""}
        if not info.get("signed_in"):
            log(
                f"[gmail-setup] Chrome profile '{prof}' is open at Google Sign-In. "
                f"Please sign into your QA Gmail account manually in Chrome (waiting up to {int(timeout)}s)..."
            )
            deadline = time.monotonic() + max(15.0, float(timeout))
            while time.monotonic() < deadline:
                time.sleep(2.5)
                try:
                    cur = drv.eval_js(INSPECT_CHROME_GMAIL_SESSION_JS)
                except Exception:
                    continue
                if isinstance(cur, dict) and cur.get("signed_in"):
                    info = cur
                    break
        if info.get("signed_in"):
            updates: dict[str, Any] = {"chrome_gmail_profile": prof}
            if info.get("email"):
                updates["gmail_email"] = str(info["email"])
            save_mail_config(updates, sf_root=sf_root)
            log(f"[gmail-setup] Verified Gmail session in profile '{prof}' ({info.get('email') or 'signed in'}). Closing Chrome gracefully to flush cookies...")
        info["profile"] = prof
        return info
