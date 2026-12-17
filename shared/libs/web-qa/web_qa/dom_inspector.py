#!/usr/bin/env python3
"""
Read-Only Live DOM Semantic Inspector for Black-Box Chrome Web QA.
==================================================================
Pure browser-side JavaScript injected into the live target webpage via CDP
`Runtime.evaluate`. Discovers auth state, login/signup/logout triggers, forms,
inputs, OAuth providers, CAPTCHA/OTP gates, alerts, and safe interactive surfaces
exclusively from what a real user sees on the website — ZERO project-code access.
"""

from __future__ import annotations

import json

# Read-only DOM inspection script. Returns a plain JSON-serializable object.
INSPECT_PAGE_JS = r"""
(() => {
  const MAX_TEXT_SAMPLE = 2500;
  const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const lower = (s) => norm(s).toLowerCase();

  function cssEscape(str) {
    if (window.CSS && typeof window.CSS.escape === 'function') {
      return window.CSS.escape(str);
    }
    return String(str).replace(/([^\w-])/g, '\\$1');
  }

  function isVisible(el) {
    if (!el || el.nodeType !== 1) return false;
    if (el.hidden) return false;
    const style = window.getComputedStyle(el);
    if (!style) return false;
    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) {
      return false;
    }
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    if (rect.bottom < -200 || rect.right < -200) return false;
    return true;
  }

  function isInsideModal(el) {
    if (!el || !el.closest) return false;
    if (el.closest('[role="dialog"], [aria-modal="true"], dialog[open], .modal.show, .modal[open]')) {
      return true;
    }
    let cur = el.parentElement;
    let hops = 0;
    while (cur && cur !== document.body && hops < 8) {
      const st = window.getComputedStyle(cur);
      const z = parseInt(st && st.zIndex ? st.zIndex : '0', 10) || 0;
      if (st && st.position === 'fixed' && z >= 20) return true;
      cur = cur.parentElement;
      hops += 1;
    }
    return false;
  }

  function buildUniqueSelector(el) {
    if (!el || el.nodeType !== 1) return '';
    const tag = (el.tagName || '').toLowerCase();
    const testId = el.getAttribute('data-testid') || el.getAttribute('data-cy') || el.getAttribute('data-qa');
    if (testId && testId.length <= 80) {
      const attr = el.hasAttribute('data-testid')
        ? 'data-testid'
        : (el.hasAttribute('data-cy') ? 'data-cy' : 'data-qa');
      const sel = `[${attr}="${testId.replace(/"/g, '\\"')}"]`;
      try {
        if (document.querySelectorAll(sel).length === 1) return sel;
      } catch (_) {}
    }
    if (el.id && el.id.length <= 80) {
      const sel = '#' + cssEscape(el.id);
      try {
        if (document.querySelectorAll(sel).length === 1) return sel;
      } catch (_) {}
    }
    const name = el.getAttribute('name');
    if (name && (tag === 'input' || tag === 'textarea' || tag === 'select') && name.length <= 80) {
      const sel = `${tag}[name="${name.replace(/"/g, '\\"')}"]`;
      try {
        if (document.querySelectorAll(sel).length === 1) return sel;
      } catch (_) {}
    }
    if (tag === 'a') {
      const href = el.getAttribute('href');
      if (href && href.length <= 120 && !href.includes('"')) {
        const sel = `a[href="${href}"]`;
        try {
          if (document.querySelectorAll(sel).length === 1) return sel;
        } catch (_) {}
      }
    }

    const parts = [];
    let cur = el;
    let depth = 0;
    while (cur && cur.nodeType === 1 && depth < 9) {
      const cTag = (cur.tagName || '').toLowerCase();
      if (cur.id && cur.id.length <= 80) {
        const idSel = '#' + cssEscape(cur.id);
        try {
          if (document.querySelectorAll(idSel).length === 1) {
            parts.unshift(idSel);
            break;
          }
        } catch (_) {}
      }
      let seg = cTag;
      const parent = cur.parentElement;
      if (parent) {
        const sameTagSiblings = Array.from(parent.children).filter(
          (ch) => (ch.tagName || '').toLowerCase() === cTag
        );
        if (sameTagSiblings.length > 1) {
          seg += `:nth-of-type(${sameTagSiblings.indexOf(cur) + 1})`;
        }
      }
      parts.unshift(seg);
      const candidate = parts.join(' > ');
      try {
        if (document.querySelectorAll(candidate).length === 1) return candidate;
      } catch (_) {}
      cur = parent;
      depth += 1;
    }
    return parts.join(' > ');
  }

  function getLabelText(input) {
    const pieces = [];
    if (input.labels && input.labels.length) {
      for (const lbl of input.labels) {
        pieces.push(norm(lbl.innerText || lbl.textContent));
      }
    }
    if (input.id) {
      try {
        const explicit = document.querySelector(`label[for="${cssEscape(input.id)}"]`);
        if (explicit) pieces.push(norm(explicit.innerText || explicit.textContent));
      } catch (_) {}
    }
    const parentLabel = input.closest && input.closest('label');
    if (parentLabel) pieces.push(norm(parentLabel.innerText || parentLabel.textContent));
    const ariaLabel = input.getAttribute('aria-label');
    if (ariaLabel) pieces.push(norm(ariaLabel));
    const labelledBy = input.getAttribute('aria-labelledby');
    if (labelledBy) {
      for (const lid of labelledBy.split(/\s+/)) {
        const node = document.getElementById(lid);
        if (node) pieces.push(norm(node.innerText || node.textContent));
      }
    }
    // Check preceding sibling label/span in tight field wrappers
    const wrapper = input.parentElement;
    if (wrapper && pieces.length === 0) {
      const siblingLabel = wrapper.querySelector('label, span, p');
      if (siblingLabel && siblingLabel !== input) {
        const txt = norm(siblingLabel.innerText || siblingLabel.textContent);
        if (txt && txt.length <= 60) pieces.push(txt);
      }
    }
    return Array.from(new Set(pieces.filter(Boolean))).join(' | ');
  }

  // Bilingual English + Vietnamese matchers
  const RE_LOGIN = /\b(sign[\s-]?in|log[\s-]?in|login|signin)\b|đăng\s*nhập|vào\s*tài\s*khoản/i;
  const RE_SIGNUP = /\b(sign[\s-]?up|signup|register|create\s*(a\s*|an\s*|free\s*)?account|create\s*one|join\s*free|get\s*started|start\s*free)\b|đăng\s*k[ýí]|tạo\s*tài\s*khoản|tạo\s*mới|bắt\s*đầu\s*miễn\s*phí|dùng\s*thử/i;
  const RE_LOGOUT = /\b(log[\s-]?out|logout|sign[\s-]?out|signout)\b|đăng\s*xuất|thoát\s*tài\s*khoản/i;
  const RE_OAUTH = /\b(google|github|apple|facebook|discord|microsoft|twitter|x\.com|sso|continue\s+with)\b|đăng\s*nhập\s*bằng\s*(google|github|apple|facebook)/i;
  const RE_ACCOUNT_MENU = /\b(my\s*account|user\s*menu|profile|avatar)\b|tài\s*khoản\s*của\s*tôi|hồ\s*sơ|cá\s*nhân/i;
  const RE_DESTRUCTIVE = /\b(delete|remove|destroy|drop|erase|purge|clear\s*all|reset|revoke|deactivate|close\s*account|cancel\s*subscription|unsubscribe|pay|checkout|purchase|subscribe|upgrade|billing|buy|sell|long|short|place\s*order|submit\s*order|execute|trade\s*now|withdraw|deposit|transfer|send\s*funds|connect\s*wallet|log[\s-]?out|logout|sign[\s-]?out)\b|x[oó]a|gỡ\s*bỏ|h[ủu]y\s*(gói|đăng\s*k[ýí])|thanh\s*toán|mua\s*ngay|\b(mua|bán)\b|đặt\s*lệnh|vào\s*lệnh|rút\s*tiền|nạp\s*tiền|chuyển\s*tiền|kh[oó]a\s*tài\s*khoản|đóng\s*tài\s*khoản|đăng\s*xuất/i;
  const RE_TOTP_2FA = /\b(google\s*authenticator|microsoft\s*authenticator|authenticator(\s*app)?|authy|1password|bitwarden|apple\s*passwords|totp|2fa|two[- ]?factor|2[- ]?step\s*verif\w*|multi[- ]?factor|mfa|backup\s*code|recovery\s*code)\b|xác\s*thực\s*(hai|2|đa)\s*(lớp|yếu\s*tố|bước)|ứng\s*dụng\s*xác\s*thực|mã\s*(dự\s*phòng|khôi\s*phục)/i;
  const RE_TRUST_DEVICE = /\b(trust\s*(this\s*)?(device|browser)|don'?t\s*ask\s*again|remember\s*(this\s*)?(device|browser))\b|tin\s*cậy\s*thiết\s*bị|không\s*hỏi\s*lại\s*trên\s*thiết\s*bị/i;
  const RE_EMAIL_VERIFY_EXPLICIT = /\b(verify\s+your\s+email|check\s+your\s+(email|inbox)|sent\s+(to\s+)?your\s+email|confirmation\s+email|confirm\s+your\s+email|magic\s+link|sign[- ]?in\s+link\s+(was\s+|has\s+been\s+)?sent|sent\s+(you\s+)?a\s+(sign[- ]?in|log[- ]?in)\s+link|resend\s+(code|email|verification|link))\b|xác\s*(minh|thực)\s*email|kiểm\s*tra\s*(email|hộp\s*thư)|gửi\s*lại\s*(mã|email)|đã\s*gửi\s*(liên\s*kết|link)\s*đăng\s*nhập/i;
  const RE_EMAIL_VERIFY = /\b(verify\s+your\s+email|check\s+your\s+(email|inbox)|confirmation\s+email|confirm\s+your\s+email|verification\s+code|enter\s+(the\s+)?(6-digit\s+)?code|magic\s+link|sign[- ]?in\s+link\s+(was\s+|has\s+been\s+)?sent|sent\s+(you\s+)?a\s+(sign[- ]?in|log[- ]?in)\s+link|resend\s+(code|email|verification|link)|one-time\s+passcode)\b|xác\s*(minh|thực)\s*email|kiểm\s*tra\s*(email|hộp\s*thư)|mã\s*xác\s*(thực|nhận)|nhập\s*mã\s*otp|gửi\s*lại\s*mã|đã\s*gửi\s*(liên\s*kết|link)\s*đăng\s*nhập/i;

  function detectOAuthProvider(text) {
    const s = lower(text);
    for (const p of ['google', 'github', 'apple', 'facebook', 'discord', 'microsoft', 'sso']) {
      if (s.includes(p)) return p;
    }
    return 'oauth';
  }

  function classifyInputRole(el, label, pwdIndexInForm) {
    const tag = (el.tagName || '').toLowerCase();
    const type = lower(el.getAttribute('type') || (tag === 'textarea' ? 'textarea' : 'text'));
    const roleAttr = lower(el.getAttribute('role') || '');
    const name = lower(el.getAttribute('name') || '');
    const id = lower(el.id || '');
    const placeholder = lower(el.getAttribute('placeholder') || '');
    const ac = lower(el.getAttribute('autocomplete') || '');
    const lbl = lower(label);
    const combined = `${name} ${id} ${placeholder} ${ac} ${lbl}`;

    if (type === 'checkbox' || roleAttr === 'checkbox') {
      if (/terms|privacy|agree|policy|accept|điều\s*khoản|chính\s*sách|đồng\s*ý/i.test(combined)) {
        return 'terms_checkbox';
      }
      if (RE_TRUST_DEVICE.test(combined)) {
        return 'trust_device_checkbox';
      }
      if (/remember|keep\s*me|stay\s*signed|ghi\s*nhớ|duy\s*trì/i.test(combined)) {
        return 'remember_checkbox';
      }
      return 'checkbox';
    }
    if (type === 'password') {
      if (
        pwdIndexInForm > 0 ||
        /confirm|retype|repeat|again|verify\s*pass|nhập\s*lại|xác\s*nhận|lại\s*mật\s*khẩu/i.test(combined)
      ) {
        return 'confirm_password';
      }
      return 'password';
    }
    if (
      ac === 'one-time-code' ||
      /\b(otp|totp|2fa|verification[\s_-]?code|verify[\s_-]?code|passcode|pin[\s_-]?code)\b|mã\s*xác|mã\s*otp/i.test(combined)
    ) {
      return 'otp_code';
    }
    if (type === 'email' || ac === 'email') {
      return 'email';
    }
    if (type === 'search' || /\b(search|find|filter|lookup|ticker|symbol)\b|tìm\s*kiếm|tra\s*từ/i.test(combined)) {
      return 'search';
    }
    if (type === 'tel' || ac === 'tel' || /\b(phone|mobile|telephone)\b|số\s*điện\s*thoại|điện\s*thoại/i.test(combined)) {
      return 'phone';
    }
    if (/\b(email|e-mail)\b|thư\s*điện\s*tử/i.test(combined)) {
      return 'email';
    }
    if (ac === 'given-name' || /\b(first[\s_-]?name|given[\s_-]?name)\b/i.test(combined)) {
      return 'first_name';
    }
    if (ac === 'family-name' || /\b(last[\s_-]?name|surname|family[\s_-]?name)\b/i.test(combined)) {
      return 'last_name';
    }
    if (
      ac === 'name' ||
      /\b(full[\s_-]?name|display[\s_-]?name|your\s*name|nickname)\b|họ\s*(và\s*)?tên|tên\s*hiển\s*thị|tên\s*của\s*bạn/i.test(combined) ||
      /^name$|^tên$/i.test(name || lbl)
    ) {
      return 'display_name';
    }
    if (
      ac === 'username' ||
      /\b(username|user[\s_-]?name|handle|account[\s_-]?id|login[\s_-]?id)\b|tên\s*đăng\s*nhập|tên\s*người\s*dùng/i.test(combined)
    ) {
      return 'username';
    }
    return 'other';
  }

  // 1. Page basics
  const bodyTextRaw = norm(document.body ? (document.body.innerText || '') : '');
  const headings = Array.from(document.querySelectorAll('h1, h2, h3, [role="heading"]'))
    .filter(isVisible)
    .map((el) => norm(el.innerText || el.textContent))
    .filter(Boolean)
    .slice(0, 12);

  // 2. Error overlays & blank-page detection
  const errorOverlay = {
    detected: false,
    reasons: [],
  };
  if (document.querySelector('nextjs-portal')) {
    const portalText = norm(document.querySelector('nextjs-portal').innerText || '');
    if (/error|unhandled|exception|failed/i.test(portalText)) {
      errorOverlay.detected = true;
      errorOverlay.reasons.push('nextjs_error_overlay');
    }
  }
  if (/application error:\s*a client-side exception|internal server error|something went wrong/i.test(bodyTextRaw.slice(0, 1200))) {
    errorOverlay.detected = true;
    errorOverlay.reasons.push('runtime_error_page');
  }
  if (/^404\b|page not found|không tìm thấy trang/i.test(document.title || '')) {
    errorOverlay.detected = true;
    errorOverlay.reasons.push('http_404_title');
  }
  const hasVisualCanvas = document.querySelectorAll('canvas, svg, img, video').length > 0;
  if (bodyTextRaw.length < 15 && !hasVisualCanvas) {
    errorOverlay.detected = true;
    errorOverlay.reasons.push('blank_screen');
  }

  // 3. Anti-bot / CAPTCHA / Email-Verification Gates (READ-ONLY detection)
  const captchaProviders = [];
  if (
    document.querySelector('.cf-turnstile, [data-sitekey][class*="turnstile"], input[name="cf-turnstile-response"], iframe[src*="challenges.cloudflare.com"]') ||
    Array.from(document.scripts).some((s) => /challenges\.cloudflare\.com\/turnstile/i.test(s.src || ''))
  ) {
    captchaProviders.push('cloudflare_turnstile');
  }
  if (
    document.querySelector('.g-recaptcha, iframe[src*="google.com/recaptcha"], textarea[name="g-recaptcha-response"]') ||
    Array.from(document.scripts).some((s) => /recaptcha\/api\.js/i.test(s.src || ''))
  ) {
    captchaProviders.push('recaptcha');
  }
  if (
    document.querySelector('.h-captcha, iframe[src*="hcaptcha.com"], textarea[name="h-captcha-response"]') ||
    Array.from(document.scripts).some((s) => /hcaptcha\.com/i.test(s.src || ''))
  ) {
    captchaProviders.push('hcaptcha');
  }
  if (document.querySelector('altcha-widget')) {
    captchaProviders.push('altcha');
  }
  if (
    document.querySelector('#challenge-running, #challenge-stage, #cf-challenge-running') ||
    /just a moment\.\.\./i.test(document.title || '') ||
    /verify you are human|checking your browser before accessing/i.test(bodyTextRaw.slice(0, 800))
  ) {
    captchaProviders.push('cloudflare_challenge');
  }

  const openDialogsForGates = Array.from(document.querySelectorAll('[role="dialog"], [aria-modal="true"], dialog[open]')).filter(isVisible);
  const gateScope = openDialogsForGates.length > 0 ? openDialogsForGates[openDialogsForGates.length - 1] : document;
  const emailVerificationHints = [];
  const totp2faHints = [];
  const headAndAlertTexts = [];
  const seenGateText = new Set();
  const pushGateText = (raw) => {
    const t = norm(raw);
    if (!t || t.length > 260 || seenGateText.has(t)) return;
    seenGateText.add(t);
    headAndAlertTexts.push(t);
  };
  if (openDialogsForGates.length > 0) {
    Array.from(gateScope.querySelectorAll('h1, h2, h3, [role="heading"], [role="alert"], [aria-live], p, label, span, div[class*="status"], div[class*="notice"], div[class*="verify"]'))
      .filter(isVisible)
      .slice(0, 60)
      .forEach((el) => pushGateText(el.innerText || el.textContent));
  } else {
    headings.forEach((h) => pushGateText(h));
    Array.from(document.querySelectorAll('[role="alert"], [aria-live], p, label, div[class*="status"], div[class*="notice"], div[class*="verify"]'))
      .filter(isVisible)
      .slice(0, 50)
      .forEach((el) => pushGateText(el.innerText || el.textContent));
  }
  let hasExplicitEmailVerify = false;
  for (const txt of headAndAlertTexts) {
    if (RE_TOTP_2FA.test(txt)) {
      totp2faHints.push(txt.slice(0, 180));
    }
    if (RE_EMAIL_VERIFY_EXPLICIT.test(txt)) {
      hasExplicitEmailVerify = true;
    }
    if (RE_EMAIL_VERIFY.test(txt)) {
      emailVerificationHints.push(txt.slice(0, 180));
    }
  }
  const rawTotp2faHints = totp2faHints.slice();

  // 4. Storage key names ONLY (NEVER read values!)
  const authKeyPattern = /token|auth|session|jwt|user|account|sb-|next-auth|supabase|clerk|firebase|logged|credential/i;
  const localStorageAuthKeys = [];
  const sessionStorageAuthKeys = [];
  try {
    for (let i = 0; i < window.localStorage.length; i++) {
      const k = window.localStorage.key(i);
      if (k && authKeyPattern.test(k)) localStorageAuthKeys.push(k);
    }
  } catch (_) {}
  try {
    for (let i = 0; i < window.sessionStorage.length; i++) {
      const k = window.sessionStorage.key(i);
      if (k && authKeyPattern.test(k)) sessionStorageAuthKeys.push(k);
    }
  } catch (_) {}

  // 5. Discover clickable auth & account triggers
  const triggers = {
    login: [],
    signup: [],
    logout: [],
    oauth: [],
    account_menu: [],
  };

  const clickableNodes = Array.from(
    document.querySelectorAll('a, button, [role="button"], [role="tab"], [role="menuitem"], input[type="submit"], input[type="button"]')
  ).filter(isVisible);

  const hasOpenModal = Boolean(
    Array.from(document.querySelectorAll('[role="dialog"], [aria-modal="true"], dialog[open]')).some(isVisible)
  );

  for (const el of clickableNodes) {
    const tag = (el.tagName || '').toLowerCase();
    const text = norm(el.innerText || el.textContent || el.value || '');
    const aria = norm(el.getAttribute('aria-label') || '');
    const title = norm(el.getAttribute('title') || '');
    const href = tag === 'a' ? (el.getAttribute('href') || '') : '';
    const testId = norm(el.getAttribute('data-testid') || '');
    const combined = `${text} ${aria} ${title} ${testId}`.trim();
    if (!combined && !href) continue;

    const inModal = isInsideModal(el);
    const inHeaderOrNav = Boolean(el.closest && el.closest('header, nav, [role="banner"], aside'));
    const baseItem = {
      selector: buildUniqueSelector(el),
      text: (text || aria || title).slice(0, 90),
      aria_label: aria.slice(0, 90),
      href: href.slice(0, 180),
      tag,
      in_modal: inModal,
      in_header: inHeaderOrNav,
      disabled: Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true'),
    };
    if (!baseItem.selector) continue;

    // OAuth buttons first (so "Sign in with Google" is classified as oauth, not email login trigger)
    const isIntegrationConnect = /\b(analytics|search\s*console|google\s*(ads|maps|drive|calendar|sheets|docs|tag)|fanpage|pixel|webhook|integration)\b|kết\s*nối\s*(google|facebook|fanpage|kênh)/i.test(combined);
    if (!isIntegrationConnect && RE_OAUTH.test(combined) && (RE_LOGIN.test(combined) || RE_SIGNUP.test(combined) || /continue\s+with|tiếp\s*tục\s*với|google|github|apple|facebook/i.test(combined))) {
      triggers.oauth.push({
        ...baseItem,
        provider: detectOAuthProvider(combined),
      });
      continue;
    }

    if (RE_LOGOUT.test(combined) || /\/(logout|signout|sign-out)\b/i.test(href)) {
      triggers.logout.push({
        ...baseItem,
        score: (inModal ? 30 : 0) + (inHeaderOrNav ? 20 : 10),
      });
      continue;
    }

    const isPricingText = /gói\s*đăng\s*k[ýí]|bảng\s*giá|\b(pricing|packages|plans|subscription)\b/i.test(combined);
    const isTrialStatus = /dùng\s*thử\s*[·•:\-–]\s*còn|còn\s*\d+\s*ngày|\b\d+\s*days?\s*(left|remaining)\b/i.test(combined);
    const isPricingHref = /\/(packages|pricing|plans|bang-gia|activate|billing|upgrade)\b/i.test(href);
    const isSignupHref = !isPricingHref && /\/(register|signup|sign-up|join|create-account)\b/i.test(href);
    const isLoginHref = /\/(login|signin|sign-in|auth)\b/i.test(href);
    const textMatchesSignup = !isPricingText && !isTrialStatus && !isPricingHref && RE_SIGNUP.test(combined);
    const textMatchesLogin = RE_LOGIN.test(combined);

    // Combined buttons (e.g., "Đăng nhập / Đăng ký" or "Sign In / Sign Up") register for BOTH surfaces!
    if (textMatchesSignup || (isSignupHref && !textMatchesLogin)) {
      let score = 50;
      if (inModal) score += 30;
      if (inHeaderOrNav) score += 20;
      if (isSignupHref) score += 15;
      if (/register|sign[\s-]?up|đăng\s*k[ýí]|create\s*account|tạo\s*tài\s*khoản/i.test(text || aria)) score += 20;
      triggers.signup.push({ ...baseItem, score });
    }
    if (textMatchesLogin || (isLoginHref && !isSignupHref)) {
      let score = 50;
      if (inModal) score += 30;
      if (inHeaderOrNav) score += 20;
      if (isLoginHref) score += 15;
      if (/^sign[\s-]?in$|^log[\s-]?in$|^login$|^đăng\s*nhập$/i.test(text || aria)) score += 25;
      triggers.login.push({ ...baseItem, score });
    }
    if (!textMatchesSignup && !textMatchesLogin && !isSignupHref && !isLoginHref) {
      const rect = el.getBoundingClientRect();
      const st = window.getComputedStyle(el);
      const br = parseFloat((st && st.borderRadius) || '0') || 0;
      const isTopRight = rect.top >= 0 && rect.top <= 96 && rect.right >= (window.innerWidth || 1280) * 0.72;
      const imgEl = el.querySelector('img');
      const imgSt = imgEl ? window.getComputedStyle(imgEl) : null;
      const imgBr = parseFloat((imgSt && imgSt.borderRadius) || '0') || 0;
      const hasRoundShape =
        br >= 12 ||
        imgBr >= 12 ||
        (st && /50%|9999px/.test(st.borderRadius || '')) ||
        (imgSt && /50%|9999px/.test(imgSt.borderRadius || ''));
      const isAvatarPill =
        isTopRight &&
        rect.width >= 24 &&
        rect.width <= 64 &&
        rect.height >= 24 &&
        rect.height <= 64 &&
        Math.abs(rect.width - rect.height) <= 14 &&
        hasRoundShape &&
        (/^[A-Za-z0-9]{1,2}$/.test(text) || Boolean(imgEl));
      if (
        (inHeaderOrNav || isTopRight) &&
        (RE_ACCOUNT_MENU.test(combined) ||
          isAvatarPill ||
          /[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}/i.test(text) ||
          (el.getAttribute('aria-haspopup') === 'menu' && (el.querySelector('img') || /@[a-z0-9.-]+/i.test(text))))
      ) {
        triggers.account_menu.push({ ...baseItem, score: isAvatarPill ? 55 : 40 });
      }
    }
  }

  for (const key of ['login', 'signup', 'logout', 'account_menu']) {
    triggers[key].sort((a, b) => (b.score || 0) - (a.score || 0));
    triggers[key] = triggers[key].slice(0, 12);
  }
  // Also catch clickable <div>/<span> user avatars in top-right header (works even for plain <div> navbars)
  if (triggers.account_menu.length === 0) {
    for (const img of Array.from(document.querySelectorAll('img')).filter(isVisible)) {
      const r = img.getBoundingClientRect();
      const vw = window.innerWidth || 1280;
      if (r.top < 0 || r.top > 96 || r.right < vw * 0.72) continue;
      if (r.width < 22 || r.width > 64 || r.height < 22 || r.height > 64 || Math.abs(r.width - r.height) > 14) continue;
      const st = window.getComputedStyle(img);
      const pSt = img.parentElement ? window.getComputedStyle(img.parentElement) : null;
      const br = parseFloat((st && st.borderRadius) || '0') || 0;
      const pBr = parseFloat((pSt && pSt.borderRadius) || '0') || 0;
      const isRound =
        br >= 12 || pBr >= 12 ||
        (st && /50%|9999px/.test(st.borderRadius || '')) ||
        (pSt && /50%|9999px/.test(pSt.borderRadius || ''));
      const alt = norm(img.getAttribute('alt') || '');
      if (isRound || /avatar|user|profile/i.test(alt + ' ' + (img.src || ''))) {
        const clickable = img.closest('button, a, [role="button"]') || img.parentElement || img;
        const sel = buildUniqueSelector(clickable);
        if (sel) {
          triggers.account_menu.push({
            selector: sel,
            text: alt || 'avatar',
            aria_label: norm(clickable.getAttribute('aria-label') || ''),
            href: '',
            tag: (clickable.tagName || '').toLowerCase(),
            in_modal: false,
            in_header: true,
            disabled: false,
            score: 52,
          });
          break;
        }
      }
    }
  }
  // Also discover Google Identity Services (GSI / One Tap / <GoogleLogin>) iframes
  for (const ifr of Array.from(document.querySelectorAll('iframe[src*="accounts.google.com/gsi"]')).filter(isVisible)) {
    const sel = buildUniqueSelector(ifr);
    if (sel && !triggers.oauth.some((x) => x.selector === sel)) {
      triggers.oauth.push({
        selector: sel,
        text: norm(ifr.getAttribute('title') || 'Sign in with Google'),
        aria_label: norm(ifr.getAttribute('aria-label') || ''),
        href: '',
        tag: 'iframe',
        provider: 'google',
        in_modal: isInsideModal(ifr),
        in_header: Boolean(ifr.closest && ifr.closest('header, nav, [role="banner"]')),
        disabled: false,
      });
    }
  }
  triggers.oauth = triggers.oauth.slice(0, 10);

  // 6. Discover forms & inputs (both <form> and SPA modal/div containers without <form>)
  const formContainers = [];
  const seenInputs = new Set();

  const rawForms = Array.from(document.querySelectorAll('form')).filter(isVisible);
  for (const formEl of rawForms) {
    const inputs = Array.from(
      formEl.querySelectorAll('input:not([type="hidden"]), textarea, select, [role="checkbox"]')
    ).filter(isVisible);
    if (inputs.length > 0) {
      inputs.forEach((inp) => seenInputs.add(inp));
      formContainers.push({ container: formEl, inputs });
    }
  }

  // Also capture visible SPA auth/modal containers that don't wrap inputs in <form>
  const looseInputs = Array.from(
    document.querySelectorAll('input:not([type="hidden"]), [role="checkbox"]')
  ).filter((el) => isVisible(el) && !seenInputs.has(el));
  if (looseInputs.length > 0) {
    const grouped = new Map();
    for (const inp of looseInputs) {
      const container =
        inp.closest('[role="dialog"], [aria-modal="true"], dialog[open], main, section, article') ||
        document.body;
      if (!grouped.has(container)) grouped.set(container, []);
      grouped.get(container).push(inp);
    }
    for (const [container, inputs] of grouped.entries()) {
      formContainers.push({ container, inputs });
    }
  }

  const forms = [];
  for (const { container, inputs } of formContainers) {
    const inModal = isInsideModal(container) || container.matches?.('[role="dialog"], [aria-modal="true"], dialog[open]');
    const modalAncestor = container.closest && container.closest('[role="dialog"], [aria-modal="true"], dialog[open]');
    let containerHeadingNode = container.querySelector('h1, h2, h3, [role="heading"]');
    if (!containerHeadingNode && modalAncestor) {
      containerHeadingNode = modalAncestor.querySelector('h1, h2, h3, [role="heading"]');
    }
    let heading = containerHeadingNode ? norm(containerHeadingNode.innerText || containerHeadingNode.textContent) : '';
    if (!heading && modalAncestor) {
      const lb = modalAncestor.getAttribute('aria-labelledby');
      if (lb) {
        heading = lb
          .split(/\s+/)
          .map((lid) => {
            const node = document.getElementById(lid);
            return node ? norm(node.innerText || node.textContent) : '';
          })
          .filter(Boolean)
          .join(' ');
      }
    }
    const containerText = norm(container.innerText || container.textContent).slice(0, 600);

    let pwdCount = 0;
    const fields = [];
    for (const inp of inputs) {
      const tag = (inp.tagName || '').toLowerCase();
      const inputType = lower(inp.getAttribute('type') || (tag === 'textarea' ? 'textarea' : 'text'));
      const label = getLabelText(inp);
      const role = classifyInputRole(inp, label, inputType === 'password' ? pwdCount : 0);
      if (inputType === 'password') pwdCount += 1;
      const sel = buildUniqueSelector(inp);
      if (!sel) continue;
      const isCheckbox = inputType === 'checkbox' || lower(inp.getAttribute('role') || '') === 'checkbox';
      fields.push({
        selector: sel,
        role,
        tag,
        input_type: inputType,
        name: inp.getAttribute('name') || '',
        id: inp.id || '',
        placeholder: (inp.getAttribute('placeholder') || '').slice(0, 100),
        label: label.slice(0, 120),
        autocomplete: inp.getAttribute('autocomplete') || '',
        required: Boolean(inp.required || inp.getAttribute('aria-required') === 'true'),
        disabled: Boolean(inp.disabled),
        has_value: isCheckbox ? Boolean(inp.checked || inp.getAttribute('aria-checked') === 'true') : Boolean(inp.value),
        checked: isCheckbox ? Boolean(inp.checked || inp.getAttribute('aria-checked') === 'true') : null,
      });
    }
    if (fields.length === 0) continue;

    // Detect split multi-box OTP inputs (e.g. 4..8 single-character boxes side-by-side)
    const splitOtpCandidates = [];
    for (let idx = 0; idx < inputs.length; idx++) {
      const inp = inputs[idx];
      const tag = (inp.tagName || '').toLowerCase();
      const itype = lower(inp.getAttribute('type') || 'text');
      if (tag !== 'input' || !['text', 'tel', 'number', ''].includes(itype)) continue;
      const maxLen = parseInt(inp.getAttribute('maxlength') || '0', 10) || 0;
      const imode = lower(inp.getAttribute('inputmode') || '');
      const rect = inp.getBoundingClientRect();
      if (maxLen === 1 || (imode === 'numeric' && rect.width > 0 && rect.width <= 74)) {
        splitOtpCandidates.push(idx);
      }
    }
    const isSplitOtp =
      splitOtpCandidates.length >= 4 &&
      splitOtpCandidates.length <= 8 &&
      pwdCount === 0;
    if (isSplitOtp) {
      let digitOrder = 0;
      for (const idx of splitOtpCandidates) {
        if (fields[idx]) {
          fields[idx].role = 'otp_digit';
          fields[idx].otp_index = digitOrder;
          digitOrder += 1;
        }
      }
    }

    // Locate submit button inside container
    const btns = Array.from(
      container.querySelectorAll('button, input[type="submit"], [role="button"]')
    ).filter(isVisible);
    let submitBtn = null;
    const modeSwitchTriggers = [];
    for (const btn of btns) {
      const bText = norm(btn.innerText || btn.textContent || btn.value || btn.getAttribute('aria-label') || '');
      if (RE_OAUTH.test(bText) && !/email|password/i.test(bText)) continue;
      const bType = lower(btn.getAttribute('type') || '');
      const bRole = lower(btn.getAttribute('role') || '');
      const sel = buildUniqueSelector(btn);
      if (!sel) continue;

      if (bRole === 'tab' || /don'?t have an account|already have an account|chưa có tài khoản|đã có tài khoản/i.test(bText)) {
        modeSwitchTriggers.push({ selector: sel, text: bText.slice(0, 80), role: bRole });
        continue;
      }

      const isExplicitSubmit = bType === 'submit' || (btn.tagName || '').toLowerCase() === 'input';
      const looksLikeAuthSubmit =
        RE_LOGIN.test(bText) ||
        RE_SIGNUP.test(bText) ||
        /\b(continue|submit|next|verify|confirm|send)\b|tiếp\s*tục|xác\s*nhận|gửi/i.test(bText);

      if (isExplicitSubmit || looksLikeAuthSubmit) {
        const candidateScore = (isExplicitSubmit ? 50 : 0) + (looksLikeAuthSubmit ? 30 : 0) + (bText.length > 0 && bText.length <= 40 ? 10 : 0);
        if (!submitBtn || candidateScore > submitBtn._score) {
          submitBtn = {
            selector: sel,
            text: bText.slice(0, 80),
            disabled: Boolean(btn.disabled || btn.getAttribute('aria-disabled') === 'true'),
            _score: candidateScore,
          };
        }
      }
    }

    // Also find mode-switch links/buttons/tabs in the container or parent modal
    const switchScope = container.closest('[role="dialog"], [aria-modal="true"], main, section') || container;
    for (const node of Array.from(switchScope.querySelectorAll('a, button, [role="tab"]')).filter(isVisible)) {
      const t = norm(node.innerText || node.textContent || '');
      if (!t || t.length > 80) continue;
      if (RE_OAUTH.test(t)) continue;
      if (submitBtn && buildUniqueSelector(node) === submitBtn.selector) continue;
      if (RE_SIGNUP.test(t) || RE_LOGIN.test(t)) {
        const sel = buildUniqueSelector(node);
        if (sel && !modeSwitchTriggers.some((x) => x.selector === sel)) {
          modeSwitchTriggers.push({
            selector: sel,
            text: t,
            target_mode: RE_SIGNUP.test(t) ? 'signup' : 'login',
          });
        }
      }
    }

    // Classify form_kind
    const roleSet = new Set(fields.map((f) => f.role));
    const submitText = submitBtn ? submitBtn.text : '';
    const hintText = `${heading} ${submitText} ${window.location.pathname}`;
    const isCombinedAuth = RE_LOGIN.test(hintText) && RE_SIGNUP.test(hintText);
    const hasContinueSubmit = /\b(continue|next)\b|tiếp\s*tục/i.test(submitText);
    let formKind = 'other';
    if ((roleSet.has('otp_code') || roleSet.has('otp_digit')) && !roleSet.has('password')) {
      formKind = 'otp';
    } else if (roleSet.has('search') && !roleSet.has('password') && !roleSet.has('email')) {
      formKind = 'search';
    } else if (
      isCombinedAuth &&
      roleSet.has('email') &&
      !roleSet.has('confirm_password') &&
      !roleSet.has('display_name') &&
      !roleSet.has('terms_checkbox') &&
      fields.length <= 2
    ) {
      // Unified email-first auth modal (e.g. "Sign in or sign up" / "Đăng nhập hoặc đăng ký")
      formKind = 'login';
    } else if (
      roleSet.has('confirm_password') ||
      (roleSet.has('password') && (roleSet.has('display_name') || roleSet.has('first_name') || roleSet.has('terms_checkbox'))) ||
      ((roleSet.has('email') || roleSet.has('username') || roleSet.has('password')) && RE_SIGNUP.test(hintText) && !RE_LOGIN.test(submitText) && !isCombinedAuth)
    ) {
      formKind = 'signup';
    } else if (
      roleSet.has('password') &&
      (roleSet.has('email') || roleSet.has('username') || roleSet.has('other') || RE_LOGIN.test(hintText) || (inModal && fields.length <= 3))
    ) {
      formKind = 'login';
    } else if (
      roleSet.has('email') &&
      !roleSet.has('phone') &&
      fields.length <= 2 &&
      (RE_LOGIN.test(hintText) || RE_SIGNUP.test(hintText) || (inModal && hasContinueSubmit))
    ) {
      formKind = RE_SIGNUP.test(hintText) && !RE_LOGIN.test(hintText) ? 'signup' : 'login';
    }

    if (submitBtn) delete submitBtn._score;
    const trustDeviceField = fields.find((f) => f.role === 'trust_device_checkbox') || null;

    forms.push({
      form_kind: formKind,
      is_split_otp: Boolean(isSplitOtp),
      is_combined_auth: Boolean(isCombinedAuth),
      in_modal: Boolean(inModal),
      heading: heading.slice(0, 120),
      field_roles: Array.from(roleSet),
      fields,
      submit_button: submitBtn,
      trust_device_selector: trustDeviceField ? trustDeviceField.selector : null,
      mode_switch_triggers: modeSwitchTriggers.slice(0, 8),
      text_snippet: containerText.slice(0, 260),
    });
  }

  // Sort modal forms first, then auth forms
  forms.sort((a, b) => {
    const score = (f) =>
      (f.in_modal ? 100 : 0) +
      (f.form_kind === 'signup' || f.form_kind === 'login' || f.form_kind === 'otp' ? 50 : 0) +
      f.fields.length;
    return score(b) - score(a);
  });

  // 7. Alerts, error banners, and invalid input messages
  const alerts = [];
  const alertSeen = new Set();
  for (const el of Array.from(
    document.querySelectorAll('[role="alert"], [aria-live="assertive"], [aria-live="polite"], [data-sonner-toast], .toast, .alert, .error, .error-message, [class*="error"], [class*="alert"]')
  ).filter(isVisible)) {
    const txt = norm(el.innerText || el.textContent);
    if (!txt || txt.length < 3 || txt.length > 260) continue;
    // Skip large page containers that merely happen to have "error" in a utility class
    if (el.querySelectorAll('form, section, main').length > 0) continue;
    if (!alertSeen.has(txt)) {
      alertSeen.add(txt);
      alerts.push(txt);
    }
    if (alerts.length >= 12) break;
  }
  for (const inp of Array.from(document.querySelectorAll('input:invalid, textarea:invalid, select:invalid')).filter(isVisible)) {
    const msg = norm(inp.validationMessage || '');
    if (msg && !alertSeen.has(msg)) {
      alertSeen.add(msg);
      alerts.push(`input(${inp.name || inp.type || 'field'}): ${msg}`);
    }
  }

  // 8. Compute Auth State (authenticated vs unauthenticated vs unknown)
  // Recognize signed-in workspace profile buttons showing a user's email inside sidebar/header/nav
  if (triggers.account_menu.length === 0) {
    const RE_EMAIL_TXT = /[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}/i;
    for (const el of Array.from(document.querySelectorAll('aside button, aside a, nav button, header button')).filter(isVisible)) {
      const txt = norm(el.innerText || el.textContent || '');
      if (txt && txt.length <= 120 && RE_EMAIL_TXT.test(txt)) {
        triggers.account_menu.push({
          selector: buildUniqueSelector(el),
          tag: el.tagName.toLowerCase(),
          text: txt.slice(0, 80),
          aria_label: norm(el.getAttribute('aria-label') || ''),
          in_header: true,
          in_modal: false,
        });
        break;
      }
    }
  }

  const authSignals = [];
  const unauthSignals = [];
  if (triggers.logout.length > 0) authSignals.push(`logout_trigger:${triggers.logout[0].text}`);
  if (triggers.account_menu.length > 0) authSignals.push(`account_menu:${triggers.account_menu[0].text || triggers.account_menu[0].aria_label}`);
  if (localStorageAuthKeys.length > 0) authSignals.push(`localStorage_keys:${localStorageAuthKeys.slice(0, 4).join(',')}`);
  if (sessionStorageAuthKeys.length > 0) authSignals.push(`sessionStorage_keys:${sessionStorageAuthKeys.slice(0, 4).join(',')}`);

  const visibleAuthForms = forms.filter((f) => f.form_kind === 'login' || f.form_kind === 'signup');
  if (visibleAuthForms.length > 0) unauthSignals.push(`auth_form:${visibleAuthForms[0].form_kind}`);
  if (triggers.login.length > 0) unauthSignals.push(`login_trigger:${triggers.login[0].text}`);
  if (triggers.signup.length > 0) unauthSignals.push(`signup_trigger:${triggers.signup[0].text}`);
  if (/\/(login|signin|sign-in|register|signup|sign-up|auth)\b/i.test(window.location.pathname)) {
    unauthSignals.push(`auth_route:${window.location.pathname}`);
  }

  let authState = 'unknown';
  let authConfidence = 0.3;
  const RE_STRICT_AUTH_LABEL = /\b(sign[\s-]?in|log[\s-]?in|login|signin|sign[\s-]?up|signup|register|create\s*account)\b|đăng\s*nhập|đăng\s*k[ýí]|tạo\s*tài\s*khoản/i;
  const strongLoginTriggers = triggers.login.filter((t) => t.in_header || t.in_modal || RE_STRICT_AUTH_LABEL.test(t.text || ''));
  const strongSignupTriggers = triggers.signup.filter((t) => t.in_header || t.in_modal || RE_STRICT_AUTH_LABEL.test(t.text || ''));
  const hasStrongAuthTriggers = strongLoginTriggers.length > 0 || strongSignupTriggers.length > 0;
  const hasAnyAuthTriggers = triggers.login.length > 0 || triggers.signup.length > 0;
  if (triggers.logout.length > 0 && visibleAuthForms.length === 0 && !hasStrongAuthTriggers) {
    authState = 'authenticated';
    authConfidence = 0.95;
  } else if (visibleAuthForms.length > 0 && triggers.logout.length === 0) {
    authState = 'unauthenticated';
    authConfidence = 0.92;
  } else if (hasStrongAuthTriggers && triggers.logout.length === 0) {
    authState = 'unauthenticated';
    authConfidence = strongLoginTriggers.length > 0 ? 0.88 : 0.82;
  } else if (triggers.account_menu.length > 0 && !hasStrongAuthTriggers && visibleAuthForms.length === 0) {
    authState = 'authenticated';
    authConfidence = 0.82;
  } else if (localStorageAuthKeys.length > 0 && !hasStrongAuthTriggers && visibleAuthForms.length === 0) {
    authState = 'authenticated';
    authConfidence = 0.65;
  } else if (hasAnyAuthTriggers && triggers.logout.length === 0) {
    authState = 'unauthenticated';
    authConfidence = 0.7;
  }

  const hasOtpForm = forms.some((f) => f.form_kind === 'otp');
  const hasModalCredentialInput = forms.some(
    (f) => f.in_modal && (f.field_roles.includes('password') || f.field_roles.includes('email'))
  );
  const on2faPath = /\/(2fa|two[-_]?factor|mfa|totp|otp|challenge)\b/i.test(window.location.pathname || '');
  const totp2faDetected =
    rawTotp2faHints.length > 0 &&
    (hasOtpForm || on2faPath || (openDialogsForGates.length > 0 && !hasModalCredentialInput));
  // When an active modal/page explicitly asks for authenticator-app TOTP (without email-sent cues),
  // do not also flag it as an email-verification gate.
  const emailVerificationDetected = hasExplicitEmailVerify || (emailVerificationHints.length > 0 && !totp2faDetected);
  const oauthOnlyDetected =
    triggers.oauth.length > 0 &&
    !hasOtpForm &&
    !hasModalCredentialInput &&
    visibleAuthForms.every((f) => !f.field_roles.includes('password') && !f.field_roles.includes('email'));

  // 9. Safe interactive surfaces for post-auth black-box exploration
  const navLinks = [];
  const seenNavPaths = new Set();
  for (const a of Array.from(document.querySelectorAll('a[href]')).filter(isVisible)) {
    const rawHref = a.getAttribute('href') || '';
    if (!rawHref || rawHref.startsWith('#') || rawHref.startsWith('mailto:') || rawHref.startsWith('tel:') || rawHref.startsWith('javascript:')) {
      continue;
    }
    let resolved;
    try {
      resolved = new URL(rawHref, window.location.href);
    } catch (_) {
      continue;
    }
    if (resolved.origin !== window.location.origin) continue;
    const text = norm(a.innerText || a.textContent || a.getAttribute('aria-label') || '');
    if (RE_DESTRUCTIVE.test(text) || RE_DESTRUCTIVE.test(resolved.pathname)) continue;
    if (/\/(login|signin|sign-in|register|signup|sign-up|logout|signout)\b/i.test(resolved.pathname)) continue;
    const key = resolved.pathname + resolved.search;
    if (seenNavPaths.has(key)) continue;
    seenNavPaths.add(key);
    const inNav = Boolean(a.closest && a.closest('nav, header, aside, [role="navigation"]'));
    navLinks.push({
      url: resolved.href,
      pathname: resolved.pathname,
      text: text.slice(0, 80),
      selector: buildUniqueSelector(a),
      in_nav: inNav,
    });
  }
  navLinks.sort((a, b) => Number(b.in_nav) - Number(a.in_nav));

  const tabs = [];
  for (const tab of Array.from(document.querySelectorAll('[role="tab"]')).filter(isVisible)) {
    const text = norm(tab.innerText || tab.textContent || tab.getAttribute('aria-label') || '');
    if (!text || RE_DESTRUCTIVE.test(text)) continue;
    const sel = buildUniqueSelector(tab);
    if (!sel) continue;
    tabs.push({
      selector: sel,
      text: text.slice(0, 60),
      selected: tab.getAttribute('aria-selected') === 'true',
      in_modal: isInsideModal(tab),
    });
  }

  const searchInputs = [];
  for (const inp of Array.from(document.querySelectorAll('input:not([type="hidden"])')).filter(isVisible)) {
    const role = classifyInputRole(inp, getLabelText(inp), 0);
    if (role !== 'search') continue;
    const sel = buildUniqueSelector(inp);
    if (!sel) continue;
    searchInputs.push({
      selector: sel,
      placeholder: (inp.getAttribute('placeholder') || '').slice(0, 80),
      label: getLabelText(inp).slice(0, 80),
    });
  }

  const safeButtons = [];
  for (const btn of Array.from(document.querySelectorAll('button, [role="button"]')).filter(isVisible)) {
    if (btn.disabled || btn.getAttribute('aria-disabled') === 'true') continue;
    const text = norm(btn.innerText || btn.textContent || btn.getAttribute('aria-label') || '');
    if (!text || text.length > 60) continue;
    if (RE_DESTRUCTIVE.test(text) || RE_LOGIN.test(text) || RE_SIGNUP.test(text) || RE_OAUTH.test(text)) continue;
    const sel = buildUniqueSelector(btn);
    if (!sel) continue;
    safeButtons.push({
      selector: sel,
      text,
      in_modal: isInsideModal(btn),
    });
    if (safeButtons.length >= 16) break;
  }

  const captchaTokenNode = document.querySelector(
    'input[name="cf-turnstile-response"], textarea[name="g-recaptcha-response"], textarea[name="h-captcha-response"]'
  );
  const captchaSolved = Boolean(captchaTokenNode && String(captchaTokenNode.value || '').trim().length > 10);

  return {
    url: window.location.href,
    origin: window.location.origin,
    pathname: window.location.pathname,
    title: document.title || '',
    lang: document.documentElement ? (document.documentElement.lang || '') : '',
    ready_state: document.readyState || '',
    has_open_modal: hasOpenModal,
    visible_text_len: bodyTextRaw.length,
    body_text_sample: bodyTextRaw.slice(0, MAX_TEXT_SAMPLE),
    headings,
    error_overlay: errorOverlay,
    gates: {
      captcha_detected: captchaProviders.length > 0,
      captcha_solved: captchaSolved,
      captcha_providers: captchaProviders,
      email_verification_detected: emailVerificationDetected,
      email_verification_hints: emailVerificationDetected ? emailVerificationHints.slice(0, 6) : [],
      totp_2fa_detected: totp2faDetected,
      totp_2fa_hints: totp2faHints.slice(0, 6),
      oauth_only_detected: oauthOnlyDetected,
    },
    auth_state: {
      state: authState,
      confidence: authConfidence,
      authenticated_signals: authSignals,
      unauthenticated_signals: unauthSignals,
      local_storage_auth_keys: localStorageAuthKeys.slice(0, 15),
      session_storage_auth_keys: sessionStorageAuthKeys.slice(0, 15),
    },
    triggers,
    forms: forms.slice(0, 8),
    alerts,
    explore_targets: {
      nav_links: navLinks.slice(0, 24),
      tabs: tabs.slice(0, 16),
      search_inputs: searchInputs.slice(0, 6),
      safe_buttons: safeButtons.slice(0, 16),
    },
  };
})()
"""


def build_find_text_selector_js(target_text: str, exact: bool = False) -> str:
    """Return JS snippet that locates a visible clickable element matching text/aria-label."""
    t_json = json.dumps(target_text.strip())
    exact_js = "true" if exact else "false"
    return f"""
(() => {{
  const query = String({t_json}).toLowerCase();
  const exact = {exact_js};
  const norm = (s) => String(s || '').replace(/\\s+/g, ' ').trim();
  function isVisible(el) {{
    if (!el || el.nodeType !== 1 || el.hidden) return false;
    const st = window.getComputedStyle(el);
    if (!st || st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }}
  const nodes = Array.from(document.querySelectorAll('a, button, [role="button"], [role="tab"], [role="menuitem"], label, input[type="submit"], input[type="button"]')).filter(isVisible);
  let best = null;
  let bestScore = -1;
  for (const el of nodes) {{
    const txt = norm(el.innerText || el.textContent || el.value || el.getAttribute('aria-label') || '').toLowerCase();
    if (!txt) continue;
    let score = -1;
    if (txt === query) score = 100;
    else if (!exact && txt.includes(query)) score = 70 - Math.min(30, txt.length - query.length);
    if (score > bestScore) {{
      const r = el.getBoundingClientRect();
      bestScore = score;
      best = {{
        x: r.left + r.width / 2,
        y: r.top + r.height / 2,
        text: norm(el.innerText || el.textContent || el.value || el.getAttribute('aria-label') || '').slice(0, 120),
        tag: (el.tagName || '').toLowerCase(),
      }};
    }}
  }}
  return best;
}})()
"""


def build_element_center_js(selector: str) -> str:
    """Return JS that scrolls selector into view and returns its viewport bounding box center."""
    sel_json = json.dumps(selector)
    return f"""
(() => {{
  const el = document.querySelector({sel_json});
  if (!el) return {{ found: false }};
  try {{ el.scrollIntoView({{ block: 'center', inline: 'center', behavior: 'instant' }}); }} catch (_) {{}}
  const r = el.getBoundingClientRect();
  const vw = window.innerWidth || 1280;
  const vh = window.innerHeight || 800;
  const inViewport = r.width > 0 && r.height > 0 && r.right > 0 && r.bottom > 0 && r.left < vw && r.top < vh;
  const cx = Math.min(Math.max(r.left + r.width / 2, 2), Math.max(2, vw - 2));
  const cy = Math.min(Math.max(r.top + r.height / 2, 2), Math.max(2, vh - 2));
  const centerInsideEl = cx >= r.left && cx <= r.right && cy >= r.top && cy <= r.bottom;
  return {{
    found: true,
    visible: inViewport && centerInsideEl,
    x: cx,
    y: cy,
    width: r.width,
    height: r.height,
    tag: (el.tagName || '').toLowerCase(),
    input_type: (el.getAttribute('type') || '').toLowerCase(),
    text: String(el.innerText || el.textContent || el.value || '').replace(/\\s+/g, ' ').trim().slice(0, 120),
  }};
}})()
"""


def build_set_input_value_js(selector: str, value: str) -> str:
    """SPA-safe fallback JS setter (React/Vue/Svelte native value descriptor + InputEvent)."""
    sel_json = json.dumps(selector)
    val_json = json.dumps(value)
    return f"""
(() => {{
  const el = document.querySelector({sel_json});
  if (!el) return {{ ok: false, reason: 'not_found' }};
  el.focus();
  const tag = (el.tagName || '').toLowerCase();
  const proto = tag === 'textarea'
    ? window.HTMLTextAreaElement.prototype
    : (tag === 'select' ? window.HTMLSelectElement.prototype : window.HTMLInputElement.prototype);
  const desc = Object.getOwnPropertyDescriptor(proto, 'value');
  if (desc && typeof desc.set === 'function') {{
    desc.set.call(el, {val_json});
  }} else {{
    el.value = {val_json};
  }}
  el.dispatchEvent(new Event('input', {{ bubbles: true }}));
  el.dispatchEvent(new Event('change', {{ bubbles: true }}));
  return {{ ok: true, value_matches: el.value === {val_json} }};
}})()
"""


def build_clear_input_js(selector: str) -> str:
    """Focus and clear an input cleanly before typing via CDP Input.insertText."""
    sel_json = json.dumps(selector)
    return f"""
(() => {{
  const el = document.querySelector({sel_json});
  if (!el) return {{ ok: false }};
  el.focus();
  const tag = (el.tagName || '').toLowerCase();
  const proto = tag === 'textarea' ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
  const desc = Object.getOwnPropertyDescriptor(proto, 'value');
  if (desc && typeof desc.set === 'function') {{
    desc.set.call(el, '');
  }} else {{
    el.value = '';
  }}
  el.dispatchEvent(new Event('input', {{ bubbles: true }}));
  return {{ ok: true }};
}})()
"""


def build_verify_input_value_js(selector: str, expected: str) -> str:
    sel_json = json.dumps(selector)
    val_json = json.dumps(expected)
    return f"""
(() => {{
  const el = document.querySelector({sel_json});
  if (!el) return {{ found: false, matches: false }};
  return {{ found: true, matches: String(el.value || '') === String({val_json}) }};
}})()
"""


def build_set_checkbox_js(selector: str, checked: bool = True) -> str:
    sel_json = json.dumps(selector)
    desired = "true" if checked else "false"
    return f"""
(() => {{
  const el = document.querySelector({sel_json});
  if (!el) return {{ ok: false, reason: 'not_found' }};
  const isCustom = (el.getAttribute('role') || '').toLowerCase() === 'checkbox';
  const cur = isCustom ? (el.getAttribute('aria-checked') === 'true') : Boolean(el.checked);
  if (cur !== {desired}) {{
    el.click();
  }}
  const after = isCustom ? (el.getAttribute('aria-checked') === 'true') : Boolean(el.checked);
  return {{ ok: true, checked: after }};
}})()
"""
