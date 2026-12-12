#!/usr/bin/env python3
"""
Black-Box Autonomous Multi-Step Onboarding Handler
==================================================
Automatically detects and completes post-signup / post-login onboarding wizards
purely from live rendered Chrome DOM (ZERO project-code assumptions):
  - Multi-step wizards, welcome modals, workspace/organization/brand setup,
    profile completion, role/goal/team-size surveys
  - Supports text/URL/number/date/tel/textarea inputs, native `<select>`,
    custom ARIA comboboxes/listboxes (Radix/Shadcn/MUI/HeadlessUI),
    radio groups, clickable choice cards/pills, and terms checkboxes
  - Smart optional-step handling: skips invite-teammates / external-integration
    prompts when a Skip trigger is present
  - Strict safety guardrails:
      * NEVER bypasses CAPTCHA / anti-bot gates (`BLOCKED: captcha_on_onboarding`)
      * NEVER submits credit-card / paid checkout forms (prefers Free/Skip,
        else stops cleanly with `BLOCKED: onboarding_paywall`)
      * NEVER clicks destructive or logout buttons
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable
from urllib.parse import urlparse

# Read-only DOM inspector specifically tailored to onboarding wizards & setup modals
INSPECT_ONBOARDING_JS = r"""
(() => {
  const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const lower = (s) => norm(s).toLowerCase();

  function isVisible(el) {
    if (!el || el.nodeType !== 1 || el.hidden) return false;
    const st = window.getComputedStyle(el);
    if (!st || st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') === 0) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }

  function cssEscape(str) {
    if (window.CSS && typeof window.CSS.escape === 'function') return window.CSS.escape(str);
    return String(str).replace(/[^a-zA-Z0-9_-]/g, '\\$&');
  }

  function buildSelector(el) {
    if (!el || el.nodeType !== 1) return '';
    if (el.id && document.querySelectorAll('#' + cssEscape(el.id)).length === 1) {
      return '#' + cssEscape(el.id);
    }
    for (const attr of ['data-testid', 'data-test', 'data-cy', 'name', 'aria-label', 'placeholder']) {
      const v = el.getAttribute(attr);
      if (v && v.length <= 80) {
        const tag = el.tagName.toLowerCase();
        const cand = `${tag}[${attr}="${v.replace(/\\/g, '\\\\').replace(/"/g, '\\"')}"]`;
        try {
          if (document.querySelectorAll(cand).length === 1) return cand;
        } catch (_) {}
      }
    }
    const parts = [];
    let cur = el;
    let depth = 0;
    while (cur && cur.nodeType === 1 && depth < 7) {
      let seg = cur.tagName.toLowerCase();
      if (cur.id) {
        parts.unshift('#' + cssEscape(cur.id));
        break;
      }
      let idx = 1;
      let sib = cur.previousElementSibling;
      while (sib) {
        if (sib.tagName === cur.tagName) idx++;
        sib = sib.previousElementSibling;
      }
      seg += `:nth-of-type(${idx})`;
      parts.unshift(seg);
      if (cur.parentElement === document.body) break;
      cur = cur.parentElement;
      depth++;
    }
    const sel = parts.join(' > ');
    try {
      if (sel && document.querySelector(sel) === el) return sel;
    } catch (_) {}
    return sel;
  }

  function getFieldLabel(el) {
    const pieces = [];
    if (el.id) {
      try {
        const lbl = document.querySelector(`label[for="${cssEscape(el.id)}"]`);
        if (lbl) pieces.push(norm(lbl.innerText || lbl.textContent));
      } catch (_) {}
    }
    const wrapLabel = el.closest('label');
    if (wrapLabel) pieces.push(norm(wrapLabel.innerText || wrapLabel.textContent));
    const aria = el.getAttribute('aria-label');
    if (aria) pieces.push(norm(aria));
    const labelledBy = el.getAttribute('aria-labelledby');
    if (labelledBy) {
      for (const lid of labelledBy.split(/\s+/)) {
        const node = document.getElementById(lid);
        if (node) pieces.push(norm(node.innerText || node.textContent));
      }
    }
    const ph = el.getAttribute('placeholder');
    if (ph) pieces.push(norm(ph));
    // Look up tight field wrapper for preceding label/p/span
    let parent = el.parentElement;
    for (let up = 0; up < 2 && parent && pieces.length === 0; up++) {
      const sibLbl = parent.querySelector('label, legend, p, span');
      if (sibLbl && sibLbl !== el && !sibLbl.contains(el)) {
        const t = norm(sibLbl.innerText || sibLbl.textContent);
        if (t && t.length <= 90) pieces.push(t);
      }
      parent = parent.parentElement;
    }
    return Array.from(new Set(pieces.filter(Boolean))).join(' | ').slice(0, 180);
  }

  const url = window.location.href || '';
  const pathname = window.location.pathname || '/';
  const title = document.title || '';

  const RE_AUTH_PATH = /\/(login|signin|sign-in|register|signup|sign-up|auth|verify|reset-password|forgot-password)(?:\/|$)/i;
  const RE_ONBOARD_PATH = /\/(onboard|onboarding|welcome|setup|get-started|getting-started|wizard|create-workspace|create-org|create-organization|create-team|create-brand|workspace-setup|profile-setup|complete-profile|account-setup|first-step|survey|personalize|start|khoi-tao|thiet-lap|chao-mung)(?:\/|$)/i;
  const RE_ONBOARD_CUE = /\b(welcome\s+to|let'?s\s+(get\s+started|set\s+up)|set\s*up\s+your|create\s+(your\s+)?(first\s+)?(workspace|organization|org|company|team|brand|project|store|profile|account)|tell\s+us\s+about|complete\s+your\s+profile|personalize\s+your|almost\s+(there|done)|just\s+a\s+few\s+questions|how\s+(will\s+you|do\s+you\s+plan\s+to)\s+use|what\s+brings\s+you|what'?s\s+your\s+(role|goal|team|company|brand|website)|choose\s+your\s+(role|goal|plan|industry|focus)|select\s+your\s+(role|goals?|interests?|industry|plan)|invite\s+(your\s+)?(team|teammates|colleagues|members)|connect\s+your\s+(accounts?|channels?|store|website)|onboarding|step\s+\d+\s*(of|\/)\s*\d+)\b|chào\s*mừng|khởi\s*tạo(\s*thương\s*hiệu)?|trước\s*khi\s*bắt\s*đầu|thiết\s*lập|hoàn\s*thiện\s*hồ\s*sơ|tạo\s*(không\s*gian|tổ\s*chức|thương\s*hiệu|nhóm|dự\s*án)|cho\s*chúng\s*tôi\s*biết|chọn\s*(vai\s*trò|mục\s*tiêu|lĩnh\s*vực|gói|kênh)|mời\s*(thành\s*viên|đồng\s*đội)|bước\s+\d+\s*(trên|\/)\s*\d+/i;
  const RE_INVITE_STEP = /\b(invite\s+(your\s+)?(team|teammates|colleagues|members|friends)|add\s+team\s*members|collaborate\s+with\s+your\s+team)\b|mời\s*(thành\s*viên|đồng\s*đội|cộng\s*sự)/i;
  const RE_CONNECT_STEP = /\b(connect\s+(your\s+)?(social|channels?|accounts?|facebook|instagram|tiktok|google\s+ads|shopify|slack|github|stripe|meta|youtube)|link\s+your\s+accounts?|integrations?)\b|kết\s*nối\s*(tài\s*khoản|kênh|mạng\s*xã\s*hội|facebook|google|website|fanpage)/i;
  const RE_PAYWALL = /\b(credit\s*card|card\s*number|cvc|cvv|expiration\s*date|billing\s*details|payment\s*(method|details|information)|enter\s+your\s+card|pay\s+now|checkout)\b|thẻ\s*tín\s*dụng|số\s*thẻ|thông\s*tin\s*thanh\s*toán/i;
  const RE_FORBIDDEN_ACTION = /\b(pay\s*now|checkout|purchase|buy\s*now|subscribe\s*now|upgrade\s*now|add\s*card|add\s*payment|delete|remove|destroy|log[\s-]?out|logout|sign[\s-]?out|back|previous|go\s*back|cancel|start\s*over|try\s*again|retry|reset|re-?read|re-?scan|another\s*source|change\s*source|edit\b)\b|thanh\s*toán|mua\s*ngay|nâng\s*cấp\s*trả\s*phí|thêm\s*thẻ|x[oó]a|đăng\s*xuất|quay\s*lại|trở\s*lại|h[ủu]y|từ\s*chối|đọc\s*lại|thử\s*lại|làm\s*lại|nguồn\s*khác|cần\s*sửa|chỉnh\s*sửa|sửa\s*(lại|vài\s*chỗ)|thu\s*gọn/i;
  const RE_ADVANCE = /^(continue|next|next\s*step|save\s*(&|and)\s*(continue|finish)|save|create(\s+(workspace|organization|org|team|brand|project|profile|account))?|finish|complete(\s+setup)?|done|get\s*started|let'?s\s*(go|begin)|start(\s+(using|now|exploring|free\s*trial))?|go\s*to\s*(dashboard|app|workspace)|enter\s*(dashboard|app|workspace)|launch|submit|confirm(\s*(&|and)\s*continue)?|apply|proceed|analyze|generate|looks\s*good|tiếp\s*tục|tiếp\s*theo|bước\s*tiếp|đúng\s*rồi,?\s*tiếp\s*tục|lưu(\s*(và|&)\s*tiếp\s*tục|\s*thương\s*hiệu)?|hoàn\s*(tất|thành)|tạo(\s*(ngay|mới|không\s*gian|tổ\s*chức|thương\s*hiệu))?|khởi\s*tạo(\s*(ngay|thương\s*hiệu))?|đọc(\s*(ngay|thương\s*hiệu|website|fanpage))?|phân\s*tích(\s*(ngay|thương\s*hiệu))?|bắt\s*đầu(\s*(ngay|dùng|sử\s*dụng))?|xác\s*nhận(\s*(và|&)\s*tiếp\s*tục)?|đồng\s*ý\s*(và|&)\s*tiếp\s*tục|vào\s*(ứng\s*dụng|bảng\s*điều\s*khiển|dashboard|trang\s*chủ|workspace)|gửi(\s*ngay)?|xong)$/i;
  const RE_ADVANCE_LOOSE = /\b(continue|next\s*step|save\s*(&|and)\s*(continue|finish)|create\s+(my\s+|your\s+)?(workspace|organization|brand|project|profile|account)|complete\s+(setup|onboarding|profile)|finish\s*(setup)?|get\s*started|go\s*to\s*(dashboard|workspace|app)|start\s*using|looks\s*good|confirm\s*(&|and)\s*continue|tiếp\s*tục|đúng\s*rồi|hoàn\s*(tất|thành)|bắt\s*đầu(\s*(ngay|sử\s*dụng))?|đọc\s*(thương\s*hiệu|ngay|website|thông\s*tin)|phân\s*tích\s*(thương\s*hiệu|ngay)|khởi\s*tạo\s*thương\s*hiệu|vào\s*(dashboard|trang\s*chủ|workspace|ứng\s*dụng)|lưu\s*(và|&)\s*tiếp\s*tục)\b/i;
  const RE_SKIP = /\b(skip(\s+(for\s*now|this(\s*step)?|onboarding|setup))?|do\s*(this\s*)?later|maybe\s*later|not\s*(right\s*)?now|i'?ll\s*do\s*(this\s*)?later|continue\s*without|remind\s*me\s*later|connect\s*later|set\s*up\s*later)\b|bỏ\s*qua(\s*bước(\s*này)?)?|để\s*sau|làm\s*sau|kết\s*nối\s*sau|thiết\s*lập\s*sau|cài\s*đặt\s*sau|chưa\s*kết\s*nối/i;
  const RE_FREE_PLAN = /\b(continue\s*(with|for)\s*free|start\s*(for\s*)?free|free\s*(plan|tier|trial|forever)|try\s*(for\s*)?free|use\s*free|starter\s*free)\b|dùng\s*(thử\s*)?miễn\s*phí|gói\s*miễn\s*phí|tiếp\s*tục\s*miễn\s*phí/i;
  const RE_MANUAL_FALLBACK = /\b(enter\s*manually|describe\s*manually|write\s*manually|no\s*website|don'?t\s*have\s*a\s*website)\b|tự\s*kể|nhập\s*thủ\s*công|tự\s*nhập|tự\s*mô\s*tả/i;
  const RE_LOADING_CUE = /\b(analyzing|reading\s+(your\s+)?(website|brand|page|fanpage)|generating|setting\s+up|creating\s+your|building\s+your|please\s+wait|fetching|scanning|preparing\s+your)\b|đang\s*(đọc|phân\s*tích|tạo|khởi\s*tạo|xử\s*lý|tải|quét|chuẩn\s*bị|tìm\s*hiểu|học)/i;
  const RE_PLACEHOLDER_OPT = /^(select|choose|pick|please\s+select|--|—|none|chọn|vui\s+lòng\s+chọn)/i;
  const RE_COOKIE_BANNER = /\b(cookie|cookies|chính\s*sách\s*quyền\s*riêng\s*tư|privacy\s*policy)\b/i;

  function isInsideCookieBanner(el) {
    let cur = el;
    for (let i = 0; i < 6 && cur && cur !== document.body; i++) {
      const idCls = `${cur.id || ''} ${typeof cur.className === 'string' ? cur.className : ''} ${cur.getAttribute('aria-label') || ''}`.toLowerCase();
      if (/cookie|consent|gdpr/.test(idCls)) return true;
      const t = norm(cur.innerText || cur.textContent || '');
      if (t.length >= 25 && t.length <= 420 && RE_COOKIE_BANNER.test(t) && cur.querySelectorAll('input, textarea, select').length === 0) {
        const btns = cur.querySelectorAll('button, a, [role="button"]').length;
        if (btns >= 1 && btns <= 4) return true;
      }
      cur = cur.parentElement;
    }
    return false;
  }

  // Detect active onboarding modal vs main page scope
  const openModals = Array.from(document.querySelectorAll('[role="dialog"], [aria-modal="true"], dialog[open], [class*="modal"], [class*="drawer"]'))
    .filter((el) => {
      if (!isVisible(el)) return false;
      const r = el.getBoundingClientRect();
      return r.width >= 260 && r.height >= 160;
    });

  let scope = document.body;
  let inModal = false;
  for (const mod of openModals) {
    const mt = norm(mod.innerText || mod.textContent || '').slice(0, 1500);
    if (RE_ONBOARD_CUE.test(mt) || mod.querySelectorAll('input, select, textarea, [role="radio"], [role="combobox"]').length > 0) {
      scope = mod;
      inModal = true;
      break;
    }
  }
  if (!inModal) {
    const mainEl = document.querySelector('main');
    if (mainEl && isVisible(mainEl)) scope = mainEl;
  }

  const scopeText = norm(scope ? (scope.innerText || scope.textContent || '') : '').slice(0, 3500);
  const headings = Array.from((scope || document).querySelectorAll('h1, h2, h3, [role="heading"]'))
    .filter(isVisible)
    .map((el) => norm(el.innerText || el.textContent))
    .filter(Boolean)
    .slice(0, 10);
  const headingText = headings.join(' | ');

  // Guard: never mistake an unauthenticated Login/Signup/Password/OTP screen for onboarding
  const hasVisiblePassword = Array.from((scope || document).querySelectorAll('input[type="password"]')).some(isVisible);
  const onAuthPath = RE_AUTH_PATH.test(pathname);
  const hasCaptcha = Boolean(
    document.querySelector('iframe[src*="recaptcha"], iframe[src*="hcaptcha"], iframe[src*="challenges.cloudflare.com"], .cf-turnstile, .g-recaptcha, .h-captcha')
  );

  // Check paywall/credit card inputs
  const hasCardIframe = Boolean(document.querySelector('iframe[src*="js.stripe.com"], iframe[name^="__privateStripeFrame"], iframe[src*="checkout.paddle"], iframe[src*="braintree"]'));
  const hasCardInput = Array.from((scope || document).querySelectorAll('input[autocomplete^="cc-"], input[name*="card" i]')).some(isVisible);
  const isPaywall = hasCardIframe || hasCardInput || (RE_PAYWALL.test(scopeText) && !RE_ONBOARD_PATH.test(pathname) && scopeText.length < 1800);

  // Count top-level app navigation links (to avoid false-positives on normal full dashboards)
  const navLinksCount = Array.from(document.querySelectorAll('nav a[href], aside a[href], header a[href]'))
    .filter(isVisible)
    .filter((a) => {
      const href = a.getAttribute('href') || '';
      return href && !href.startsWith('#') && !href.startsWith('mailto:') && !/privacy|terms|help|docs/i.test(href);
    }).length;

  // Classify onboarding fields
  function classifyOnboardingRole(el, label) {
    const tag = (el.tagName || '').toLowerCase();
    const type = lower(el.getAttribute('type') || (tag === 'textarea' ? 'textarea' : 'text'));
    const name = lower(el.getAttribute('name') || '');
    const id = lower(el.id || '');
    const ph = lower(el.getAttribute('placeholder') || '');
    const ac = lower(el.getAttribute('autocomplete') || '');
    const comb = `${name} ${id} ${ph} ${ac} ${lower(label)}`;

    if (type === 'search' || (/\b(search|filter)\b|tìm\s*kiếm/i.test(comb) && el.getAttribute('role') !== 'combobox')) {
      return 'search';
    }
    if (type === 'email' || ac === 'email' || /\b(email|e-mail)\b/i.test(comb)) {
      if (/\b(invite|colleague|teammate|member|coworker|friend)\b|mời|đồng\s*đội/i.test(`${comb} ${headingText}`)) {
        return 'invite_email';
      }
      return 'email';
    }
    if (/\b(facebook|fanpage|fb\.com|instagram|tiktok|linkedin|youtube|twitter|x\.com)\b/i.test(comb)) {
      return 'social_url';
    }
    if (type === 'url' || /\b(website|web[\s_-]?url|site[\s_-]?url|homepage|domain|https?:\/\/|shop[\s_-]?url)\b|trang\s*web|đường\s*dẫn/i.test(comb)) {
      return 'website_url';
    }
    if (type === 'tel' || ac === 'tel' || /\b(phone|mobile|whatsapp|zalo)\b|điện\s*thoại|số\s*điện\s*thoại/i.test(comb)) {
      return 'phone';
    }
    if (type === 'date' || /\b(birth|dob|birthday|date)\b|ngày\s*sinh/i.test(comb)) {
      return 'date';
    }
    if (type === 'number' || /\b(team[\s_-]?size|employees|headcount|target[\s_-]?score|band|age|budget|monthly|count|quantity|members)\b|quy\s*mô|số\s*lượng|mục\s*tiêu\s*điểm/i.test(comb)) {
      if (/\b(target|band|ielts|score)\b|điểm/i.test(comb)) return 'target_score';
      if (/\b(team|employee|headcount|member|size)\b|quy\s*mô/i.test(comb)) return 'team_size';
      return 'number';
    }
    if (/\b(workspace|organization|organisation|company|business|agency|brand|store|shop|team|project|app|studio|account)[\s_-]?(name|title)\b|\b(workspace|company|organization|brand|business)\b|tên\s*(công\s*ty|tổ\s*chức|doanh\s*nghiệp|thương\s*hiệu|không\s*gian|dự\s*án|cửa\s*hàng|nhóm)/i.test(comb)) {
      return 'workspace_name';
    }
    if (/\b(slug|subdomain|handle|workspace[\s_-]?url|vanity)\b/i.test(comb)) {
      return 'slug';
    }
    if (ac === 'given-name' || /\b(first[\s_-]?name|given[\s_-]?name)\b/i.test(comb)) return 'first_name';
    if (ac === 'family-name' || /\b(last[\s_-]?name|surname|family[\s_-]?name)\b/i.test(comb)) return 'last_name';
    if (/\b(username|user[\s_-]?name)\b|tên\s*người\s*dùng/i.test(comb)) return 'username';
    if (ac === 'name' || /\b(full[\s_-]?name|your[\s_-]?name|display[\s_-]?name|nickname)\b|họ\s*(và\s*)?tên|tên\s*của\s*bạn|^name$/i.test(comb)) {
      return 'display_name';
    }
    if (/\b(job[\s_-]?title|role|position|occupation|title)\b|chức\s*vụ|vai\s*trò|nghề\s*nghiệp/i.test(comb)) {
      return 'job_title';
    }
    if (/\b(industry|niche|sector|vertical|category|market)\b|ngành|lĩnh\s*vực/i.test(comb)) {
      return 'industry';
    }
    if (/\b(country|region|location|city)\b|quốc\s*gia|thành\s*phố|địa\s*chỉ/i.test(comb)) {
      return 'country';
    }
    if (/\b(language|locale)\b|ngôn\s*ngữ/i.test(comb)) {
      return 'language';
    }
    if (tag === 'textarea' || /\b(description|about|bio|goal|objective|audience|product|summary|pitch|note|tell\s*us)\b|mô\s*tả|giới\s*thiệu|mục\s*tiêu|sản\s*phẩm/i.test(comb)) {
      return 'description';
    }
    return 'generic_text';
  }

  const fields = [];
  const checkboxes = [];
  const radioMap = new Map();
  const selects = [];
  const comboboxes = [];

  for (const el of Array.from((scope || document).querySelectorAll('input, textarea, select')).filter(isVisible)) {
    if (el.disabled || el.readOnly) continue;
    const tag = el.tagName.toLowerCase();
    const type = lower(el.getAttribute('type') || (tag === 'textarea' ? 'textarea' : (tag === 'select' ? 'select' : 'text')));
    if (['hidden', 'submit', 'button', 'image', 'reset', 'file'].includes(type)) continue;
    const sel = buildSelector(el);
    if (!sel) continue;
    const label = getFieldLabel(el);

    if (tag === 'select') {
      const opts = Array.from(el.options || []).map((o) => ({
        value: String(o.value || ''),
        text: norm(o.textContent || o.label || ''),
        disabled: Boolean(o.disabled),
        selected: Boolean(o.selected),
      }));
      const curVal = String(el.value || '');
      const curOpt = opts.find((o) => o.selected);
      const isPlaceholder = !curVal || (curOpt ? RE_PLACEHOLDER_OPT.test(curOpt.text) : false);
      selects.push({
        selector: sel,
        label,
        role: classifyOnboardingRole(el, label),
        current_value: curVal,
        needs_selection: isPlaceholder,
        options: opts.filter((o) => !o.disabled && o.value !== '' && !RE_PLACEHOLDER_OPT.test(o.text)).slice(0, 30),
      });
      continue;
    }

    if (type === 'checkbox') {
      const isTerms = /terms|privacy|agree|policy|accept|consent|điều\s*khoản|chính\s*sách|đồng\s*ý/i.test(`${label} ${el.name || ''} ${el.id || ''}`);
      checkboxes.push({
        selector: sel,
        label,
        checked: Boolean(el.checked),
        required: Boolean(el.required),
        is_terms: isTerms,
      });
      continue;
    }

    if (type === 'radio') {
      const gname = el.name || buildSelector(el.closest('[role="radiogroup"], fieldset') || el.parentElement) || 'radio_default';
      if (!radioMap.has(gname)) radioMap.set(gname, []);
      radioMap.get(gname).push({
        selector: sel,
        label: label || norm(el.value || ''),
        value: String(el.value || ''),
        checked: Boolean(el.checked),
      });
      continue;
    }

    const role = classifyOnboardingRole(el, label);
    if (role === 'search') continue;
    fields.push({
      selector: sel,
      tag,
      input_type: type,
      role,
      label,
      placeholder: norm(el.getAttribute('placeholder') || ''),
      current_value: String(el.value || ''),
      required: Boolean(el.required || el.getAttribute('aria-required') === 'true'),
      min: el.getAttribute('min') || '',
      max: el.getAttribute('max') || '',
      maxlength: el.getAttribute('maxlength') || '',
    });
  }

  // Custom ARIA checkboxes & radios
  for (const el of Array.from((scope || document).querySelectorAll('[role="checkbox"]')).filter(isVisible)) {
    if (el.getAttribute('aria-disabled') === 'true') continue;
    const sel = buildSelector(el);
    if (!sel) continue;
    const label = getFieldLabel(el) || norm(el.innerText || el.textContent || '');
    const isTerms = /terms|privacy|agree|policy|accept|consent|điều\s*khoản|chính\s*sách|đồng\s*ý/i.test(label);
    checkboxes.push({
      selector: sel,
      label,
      checked: el.getAttribute('aria-checked') === 'true',
      required: el.getAttribute('aria-required') === 'true',
      is_terms: isTerms,
    });
  }
  for (const grp of Array.from((scope || document).querySelectorAll('[role="radiogroup"]')).filter(isVisible)) {
    const items = Array.from(grp.querySelectorAll('[role="radio"]')).filter(isVisible);
    if (!items.length) continue;
    const gkey = buildSelector(grp) || 'aria_radio';
    radioMap.set(gkey, items.map((r) => ({
      selector: buildSelector(r),
      label: norm(r.innerText || r.textContent || r.getAttribute('aria-label') || ''),
      value: norm(r.getAttribute('data-value') || r.getAttribute('value') || ''),
      checked: r.getAttribute('aria-checked') === 'true' || r.getAttribute('data-state') === 'checked',
    })).filter((x) => x.selector));
  }

  // Custom ARIA comboboxes / Radix/Shadcn select triggers
  for (const el of Array.from((scope || document).querySelectorAll('[role="combobox"], button[aria-haspopup="listbox"], [data-slot="select-trigger"]')).filter(isVisible)) {
    if (el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
    const sel = buildSelector(el);
    if (!sel) continue;
    const txt = norm(el.innerText || el.textContent || el.value || '');
    const label = getFieldLabel(el);
    const needsSel = !txt || RE_PLACEHOLDER_OPT.test(txt);
    comboboxes.push({
      selector: sel,
      label,
      role: classifyOnboardingRole(el, `${label} ${txt}`),
      current_text: txt,
      needs_selection: needsSel,
    });
  }

  const radioGroups = [];
  for (const [groupName, options] of radioMap.entries()) {
    radioGroups.push({
      group: groupName,
      has_selected: options.some((o) => o.checked),
      options: options.slice(0, 15),
    });
  }

  // Detect any floating cookie consent banner button so we can dismiss it cleanly before clicking underneath
  let cookieDismissSelector = '';
  for (const el of Array.from(document.querySelectorAll('button, [role="button"]')).filter(isVisible)) {
    if (!isInsideCookieBanner(el)) continue;
    const txt = norm(el.innerText || el.textContent || '');
    if (/^(từ\s*chối|reject|decline|dismiss|close|đóng|đồng\s*ý|accept(\s*all)?|ok|got\s*it)$/i.test(txt)) {
      const sel = buildSelector(el);
      if (sel) {
        // Prefer reject/dismiss over accept if both exist
        if (!cookieDismissSelector || /từ\s*chối|reject|decline|dismiss|close|đóng/i.test(txt)) {
          cookieDismissSelector = sel;
        }
      }
    }
  }

  // Classify action buttons & clickable choice cards
  const advanceButtons = [];
  const skipButtons = [];
  const freePlanButtons = [];
  const manualFallbackButtons = [];
  const candidateCardsByParent = new Map();
  let domOrderIdx = 0;

  function collectActionButtons(rootNode, includeCards) {
    for (const el of Array.from((rootNode || document).querySelectorAll('button, a, [role="button"], input[type="submit"]')).filter(isVisible)) {
      domOrderIdx += 1;
      if (isInsideCookieBanner(el)) continue;
      const disabled = Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true');
      const txt = norm(el.innerText || el.textContent || el.value || el.getAttribute('aria-label') || '');
      if (!txt || txt.length > 140) continue;
      const sel = buildSelector(el);
      if (!sel) continue;
      const r = el.getBoundingClientRect();
      const isSubmit = (el.getAttribute('type') || '').toLowerCase() === 'submit';
      const testId = lower(el.getAttribute('data-testid') || el.getAttribute('data-test') || '');
      const hasAdvanceTestId = /(submit|next|continue|finish|complete|start|read|analyze|create|confirm|save)/i.test(testId);

      if (RE_FORBIDDEN_ACTION.test(txt) && !RE_FREE_PLAN.test(txt) && !RE_SKIP.test(txt)) {
        continue;
      }
      if (RE_FREE_PLAN.test(txt)) {
        if (!freePlanButtons.some((b) => b.selector === sel)) {
          freePlanButtons.push({ selector: sel, text: txt, disabled, dom_idx: domOrderIdx });
        }
        continue;
      }
      if (RE_SKIP.test(txt)) {
        if (!skipButtons.some((b) => b.selector === sel)) {
          skipButtons.push({ selector: sel, text: txt, disabled, dom_idx: domOrderIdx });
        }
        continue;
      }
      if (RE_MANUAL_FALLBACK.test(txt) && !disabled) {
        if (!manualFallbackButtons.some((b) => b.selector === sel)) {
          manualFallbackButtons.push({ selector: sel, text: txt, disabled, dom_idx: domOrderIdx });
        }
        continue;
      }
      if (
        RE_ADVANCE.test(txt)
        || (isSubmit && !RE_FORBIDDEN_ACTION.test(txt))
        || (hasAdvanceTestId && !RE_FORBIDDEN_ACTION.test(txt))
        || (RE_ADVANCE_LOOSE.test(txt) && txt.length <= 60)
      ) {
        if (!advanceButtons.some((b) => b.selector === sel)) {
          const isStrongForward = /\b(continue|next|finish|complete|looks\s*good|confirm)\b|tiếp\s*tục|đúng\s*rồi|hoàn\s*(tất|thành)|vào\s*(dashboard|trang\s*chủ|workspace)|bắt\s*đầu/i.test(txt);
          advanceButtons.push({
            selector: sel,
            text: txt,
            disabled,
            is_submit: isSubmit,
            dom_idx: domOrderIdx,
            score: (RE_ADVANCE.test(txt) ? 100 : 60) + (isStrongForward ? 35 : 0) + (isSubmit ? 25 : 0) + (hasAdvanceTestId ? 15 : 0) + (disabled ? -40 : 10),
          });
        }
        continue;
      }

      // Track potential survey choice cards / option tiles (buttons grouped under a shared container)
      if (includeCards && !disabled && el.tagName.toLowerCase() !== 'a' && r.width >= 56 && r.height >= 28 && txt.length <= 90) {
        const parent = el.parentElement;
        if (parent) {
          if (!candidateCardsByParent.has(parent)) candidateCardsByParent.set(parent, []);
          const selected = (
            el.getAttribute('aria-pressed') === 'true'
            || el.getAttribute('aria-selected') === 'true'
            || el.getAttribute('aria-checked') === 'true'
            || ['checked', 'on', 'active', 'selected'].includes(lower(el.getAttribute('data-state') || ''))
            || /\b(selected|active|ring-2|border-primary)\b/i.test(String(el.className || ''))
          );
          candidateCardsByParent.get(parent).push({ selector: sel, text: txt, selected });
        }
      }
    }
  }

  collectActionButtons(scope, true);
  // If wizard action buttons live in a sticky footer/header outside <main>, scan document.body too
  if (!inModal && scope !== document.body && advanceButtons.length === 0 && skipButtons.length === 0 && freePlanButtons.length === 0) {
    collectActionButtons(document.body, false);
  }
  // Prefer highest score; on tie (e.g. chat-style wizard), prefer the newest (bottom-most) button in DOM order
  advanceButtons.sort((a, b) => (b.score - a.score) || ((b.dom_idx || 0) - (a.dom_idx || 0)));

  const hasSpinner = Array.from((scope || document).querySelectorAll('[aria-busy="true"], [role="progressbar"], .animate-spin, [class*="spinner" i]'))
    .some((el) => isVisible(el));
  const hasEnabledAction = advanceButtons.some((b) => !b.disabled) || skipButtons.some((b) => !b.disabled) || freePlanButtons.some((b) => !b.disabled);
  const hasReadyChoices = choiceGroups.some((g) => !g.has_selected);
  const hasLoadingText = RE_LOADING_CUE.test(scopeText.slice(-600));
  const hasActiveSpinner = Boolean(
    (hasSpinner && !hasEnabledAction && !hasReadyChoices)
    || (hasLoadingText && !hasEnabledAction && !hasReadyChoices && fields.length === 0)
  );
  const isLoading = Boolean(
    (hasSpinner && !hasEnabledAction && fields.length === 0)
    || (hasLoadingText && !hasEnabledAction && fields.length === 0)
  );

  const choiceGroups = [];
  for (const cards of candidateCardsByParent.values()) {
    if (cards.length >= 2 && cards.length <= 16) {
      choiceGroups.push({
        has_selected: cards.some((c) => c.selected),
        options: cards,
      });
    }
  }

  // Decide whether this page/modal is an onboarding step
  const signals = [];
  const onOnboardPath = RE_ONBOARD_PATH.test(pathname);
  if (onOnboardPath) signals.push(`path:${pathname}`);
  if (RE_ONBOARD_CUE.test(headingText)) signals.push(`heading:${headingText.slice(0, 80)}`);
  else if (RE_ONBOARD_CUE.test(scopeText.slice(0, 1200))) signals.push('body_onboarding_cue');
  if (inModal && (RE_ONBOARD_CUE.test(scopeText) || advanceButtons.length > 0)) signals.push('onboarding_modal');
  if (document.querySelector('[role="progressbar"]') || /\bstep\s+\d+\s*(of|\/)\s*\d+\b|bước\s+\d+\s*(\/|trên)\s*\d+/i.test(scopeText)) {
    signals.push('step_progress');
  }

  const hasInteractiveControls =
    fields.length > 0
    || selects.length > 0
    || comboboxes.length > 0
    || radioGroups.length > 0
    || choiceGroups.length > 0
    || checkboxes.length > 0
    || advanceButtons.length > 0
    || skipButtons.length > 0
    || freePlanButtons.length > 0
    || manualFallbackButtons.length > 0
    || isLoading;

  let detected = false;
  if (!onAuthPath && !hasVisiblePassword && hasInteractiveControls) {
    if (onOnboardPath) {
      detected = true;
    } else if (inModal && signals.length >= 1 && RE_ONBOARD_CUE.test(scopeText)) {
      detected = true;
    } else if (signals.length >= 2 && navLinksCount < 5) {
      detected = true;
    } else if (signals.some((s) => s.startsWith('heading:')) && navLinksCount < 4 && (advanceButtons.length > 0 || skipButtons.length > 0)) {
      detected = true;
    }
  }

  const isInviteStep = RE_INVITE_STEP.test(`${headingText} ${scopeText.slice(0, 900)}`);
  const isConnectStep = RE_CONNECT_STEP.test(`${headingText} ${scopeText.slice(0, 900)}`);

  const fingerprint = JSON.stringify([
    pathname,
    headings.slice(0, 2),
    fields.map((f) => f.role),
    selects.length,
    comboboxes.length,
    radioGroups.length,
    choiceGroups.length,
    advanceButtons.slice(0, 1).map((b) => b.text),
  ]);

  return {
    detected,
    url,
    pathname,
    title,
    in_modal: inModal,
    signals,
    headings: headings.slice(0, 5),
    has_captcha: hasCaptcha,
    is_paywall: isPaywall,
    is_invite_step: isInviteStep,
    is_connect_step: isConnectStep,
    is_loading: isLoading,
    has_active_spinner: hasActiveSpinner,
    cookie_dismiss_selector: cookieDismissSelector,
    nav_links_count: navLinksCount,
    fingerprint,
    fields: fields.slice(0, 16),
    selects: selects.slice(0, 10),
    comboboxes: comboboxes.slice(0, 8),
    radio_groups: radioGroups.slice(0, 8),
    choice_groups: choiceGroups.slice(0, 6),
    checkboxes: checkboxes.slice(0, 10),
    advance_buttons: advanceButtons.slice(0, 6),
    skip_buttons: skipButtons.slice(0, 4),
    free_plan_buttons: freePlanButtons.slice(0, 4),
    manual_fallback_buttons: manualFallbackButtons.slice(0, 3),
  };
})()
"""

# Read-only JS to locate visible listbox/dropdown options after opening a custom ARIA combobox
INSPECT_OPEN_LISTBOX_OPTIONS_JS = r"""
(() => {
  const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  function isVisible(el) {
    if (!el || el.nodeType !== 1 || el.hidden) return false;
    const st = window.getComputedStyle(el);
    if (!st || st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }
  const RE_FORBIDDEN = /\b(delete|remove|logout|sign\s*out|pay|upgrade|enterprise\s*\$)\b/i;
  const RE_PLACEHOLDER = /^(select|choose|pick|--|—|none|chọn)/i;
  const items = [];
  const nodes = Array.from(document.querySelectorAll('[role="option"], [role="listbox"] [role="menuitem"], [data-radix-collection-item]')).filter(isVisible);
  for (const el of nodes) {
    if (el.getAttribute('aria-disabled') === 'true' || el.hasAttribute('data-disabled')) continue;
    const txt = norm(el.innerText || el.textContent || '');
    if (!txt || RE_PLACEHOLDER.test(txt) || RE_FORBIDDEN.test(txt)) continue;
    const r = el.getBoundingClientRect();
    items.push({
      text: txt.slice(0, 100),
      x: r.left + r.width / 2,
      y: r.top + r.height / 2,
    });
    if (items.length >= 25) break;
  }
  return items;
})()
"""

_PREFER_FREE_OR_SAFE_RE = re.compile(
    r"\b(free|starter|trial|personal|solo|individual|marketing|growth|product|founder|software|english|vietnam|1\s*[-–]\s*5|2\s*[-–]\s*10)\b|miễn\s*phí|cá\s*nhân|tiếng\s*anh|việt\s*nam",
    re.IGNORECASE,
)
_AVOID_PAID_OPTION_RE = re.compile(
    r"\b(enterprise|custom\s*pricing|contact\s*sales|pro\s*\$|business\s*\$|\$\d+/mo|paid\s*plan)\b|trả\s*phí",
    re.IGNORECASE,
)


_DEFAULT_SHOWCASE_WEBSITES: tuple[dict[str, str], ...] = (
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


def _pick_default_real_website(target_host: str) -> dict[str, str]:
    th = (target_host or "").lower().removeprefix("www.")
    for item in _DEFAULT_SHOWCASE_WEBSITES:
        h = (urlparse(item["website_url"]).hostname or "").lower().removeprefix("www.")
        if h and h != th and not th.endswith("." + h):
            return item
    return _DEFAULT_SHOWCASE_WEBSITES[0]


def _derive_onboarding_profile(
    origin: str,
    account: dict[str, Any] | None = None,
    overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build clean, realistic real-project profile values tailored for onboarding forms."""
    ov = {str(k).strip().lower(): str(v).strip() for k, v in (overrides or {}).items() if str(v or "").strip()}
    acct = account or {}
    host = (urlparse(origin).hostname or "studio").lower().removeprefix("www.")
    brand_base = re.sub(r"[^a-z0-9]+", "", host.split(".")[0])[:12] or "onlydict"
    ts_tail = str(int(time.time()))[-4:]
    showcase = _pick_default_real_website(host)
    is_vn_origin = host.endswith(".vn")

    display_name = ov.get("display_name") or str(acct.get("display_name") or "Anh Duc Nguyen")
    parts = display_name.split()
    first_name = ov.get("first_name") or str(acct.get("first_name") or (parts[0] if parts else "Anh"))
    last_name = ov.get("last_name") or str(acct.get("last_name") or (" ".join(parts[1:]) if len(parts) > 1 else "Nguyen"))
    username = re.sub(r"[^a-zA-Z0-9]", "", ov.get("username") or str(acct.get("username") or f"{brand_base}team{ts_tail}"))[:18] or f"onlydict{ts_tail}"
    org_name = ov.get("org_name") or ov.get("workspace_name") or ov.get("company_name") or showcase["org_name"]
    slug = re.sub(r"[^a-z0-9-]+", "-", f"{org_name.lower()}-{ts_tail}").strip("-")[:24] or f"onlydict-{ts_tail}"
    # Use a real deployed SoftwareFactory project website by default (NEVER example.com!) so AI crawlers succeed cleanly.
    website = ov.get("website_url") or ov.get("website") or showcase["website_url"]
    if not website.startswith(("http://", "https://")):
        website = "https://" + website
    social_url = ov.get("social_url") or ov.get("fanpage_url") or ov.get("facebook_url") or ""
    real_email = ov.get("email") or str(acct.get("email") or "")
    default_phone = ov.get("phone") or ("0912345678" if is_vn_origin else "+14155550199")

    return {
        "workspace_name": org_name,
        "slug": slug,
        "website_url": website,
        "social_url": social_url,
        "social_url_fallback": showcase["social_url"],
        "display_name": display_name,
        "first_name": first_name,
        "last_name": last_name,
        "username": username,
        "email": real_email or f"contact+{ts_tail}@onlydict.com",
        "phone": default_phone,
        "phone_vn": ov.get("phone_vn") or ov.get("phone") or "0912345678",
        "phone_intl": ov.get("phone_intl") or ov.get("phone") or "+14155550199",
        "job_title": ov.get("job_title") or ov.get("role") or "Product Manager",
        "industry": ov.get("industry") or showcase["industry"],
        "team_size": ov.get("team_size") or "5",
        "target_score": ov.get("target_score") or "7.5",
        "country": ov.get("country") or "Vietnam",
        "language": ov.get("language") or ("Vietnamese" if is_vn_origin else "English"),
        "date": ov.get("date") or "1996-05-15",
        "description": ov.get("description") or showcase["description"],
        "generic_text": ov.get("generic_text") or org_name,
    }


def _value_for_field(field: dict[str, Any], profile: dict[str, str], *, retry_suffix: str = "") -> str:
    role = str(field.get("role") or "generic_text")
    if role == "phone":
        hint = f"{field.get('label', '')} {field.get('placeholder', '')}".lower()
        if any(k in hint for k in ("09", "03", "08", "07", "+84", "zalo", "số điện thoại", "điện thoại", "việt nam")):
            val = profile.get("phone_vn") or "0912345678"
        else:
            val = profile.get("phone") or profile.get("phone_intl") or "0912345678"
    else:
        val = profile.get(role, profile["generic_text"])

    if role == "number" or field.get("input_type") == "number" or role in ("team_size", "target_score"):
        lo = None
        hi = None
        try:
            if str(field.get("min") or "").strip():
                lo = float(field["min"])
        except ValueError:
            pass
        try:
            if str(field.get("max") or "").strip():
                hi = float(field["max"])
        except ValueError:
            pass
        base_num = 7.5 if role == "target_score" else (5.0 if role == "team_size" else 10.0)
        if lo is not None and base_num < lo:
            base_num = lo
        if hi is not None and base_num > hi:
            base_num = hi if lo is None else (lo + hi) / 2.0
        val = str(int(base_num)) if float(base_num).is_integer() else f"{base_num:.1f}"
    elif retry_suffix and role in ("workspace_name", "slug", "username", "generic_text"):
        val = f"{val}-{retry_suffix}" if role == "slug" else f"{val}{retry_suffix}"

    try:
        max_len = int(field.get("maxlength") or 0)
        if max_len > 0 and len(val) > max_len:
            val = val[:max_len]
    except ValueError:
        pass
    return val


def _pick_best_option(options: list[dict[str, Any]], *, role: str = "") -> dict[str, Any] | None:
    if not options:
        return None
    safe = [o for o in options if not _AVOID_PAID_OPTION_RE.search(str(o.get("text") or o.get("label") or ""))]
    pool = safe or options
    for opt in pool:
        txt = str(opt.get("text") or opt.get("label") or "")
        if _PREFER_FREE_OR_SAFE_RE.search(txt):
            return opt
    return pool[0]


def complete_onboarding_flow(
    driver: Any,
    *,
    origin: str,
    account: dict[str, Any] | None = None,
    onboarding_profile: dict[str, str] | None = None,
    max_steps: int = 16,
    pace_fn: Callable[[float], None] | None = None,
    record_step_fn: Callable[..., None] | None = None,
    capture_shot_fn: Callable[[Any, str], Any] | None = None,
    add_blocker_fn: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """
    Detect and autonomously complete multi-step post-auth onboarding wizards.

    Returns:
        {
            "detected": bool,
            "status": "not_needed" | "completed" | "partial" | "blocked_captcha" | "blocked_paywall",
            "steps_completed": int,
            "fields_filled": list[str],
            "final_url": str,
        }
    """
    pace = pace_fn or (lambda s: time.sleep(max(0.0, s * 0.35)))
    record = record_step_fn or (lambda *a, **kw: None)
    shot = capture_shot_fn or (lambda *a, **kw: None)
    add_blocker = add_blocker_fn or (lambda *a, **kw: None)

    profile = _derive_onboarding_profile(origin, account=account, overrides=onboarding_profile)
    steps_completed = 0
    detected_any = False
    all_filled: list[str] = []
    last_fp = ""
    stagnant_streak = 0
    cookie_dismissed = False
    final_url = ""

    def _inspect_ob() -> dict[str, Any]:
        if hasattr(driver, "inspect_onboarding"):
            res = driver.inspect_onboarding()
        else:
            res = driver.eval_js(INSPECT_ONBOARDING_JS, timeout=15.0)
        return res if isinstance(res, dict) else {"detected": False}

    for step_idx in range(1, max(1, int(max_steps)) + 1):
        try:
            ob = _inspect_ob()
        except Exception:
            break
        final_url = str(ob.get("url") or final_url)

        if not ob.get("detected"):
            if detected_any:
                shot(driver, "onboarding_completed")
                record(
                    "onboarding",
                    "complete_onboarding",
                    "ok",
                    f"Completed {steps_completed} onboarding step(s); arrived at {final_url}",
                    url=final_url,
                )
                return {
                    "detected": True,
                    "status": "completed",
                    "steps_completed": steps_completed,
                    "fields_filled": all_filled,
                    "final_url": final_url,
                }
            return {
                "detected": False,
                "status": "not_needed",
                "steps_completed": 0,
                "fields_filled": [],
                "final_url": final_url,
            }

        detected_any = True
        # Dismiss any floating cookie consent banner once so it never covers onboarding buttons underneath!
        if not cookie_dismissed and ob.get("cookie_dismiss_selector"):
            try:
                driver.click_selector(str(ob["cookie_dismiss_selector"]))
                cookie_dismissed = True
                pace(0.35)
                ob = _inspect_ob()
            except Exception:
                cookie_dismissed = True

        # Wait patiently if an AI-powered onboarding step is currently analyzing/crawling/generating
        if ob.get("is_loading") or ob.get("has_active_spinner"):
            wait_deadline = time.monotonic() + 50.0
            for _poll in range(25):
                pace(2.0)
                try:
                    driver.wait_settled(idle_ms=900, max_wait=3.0)
                    ob = _inspect_ob()
                except Exception:
                    break
                final_url = str(ob.get("url") or final_url)
                if not ob.get("detected") or (not ob.get("is_loading") and not ob.get("has_active_spinner")) or time.monotonic() >= wait_deadline:
                    break
            if not ob.get("detected"):
                shot(driver, "onboarding_completed")
                record("onboarding", "complete_onboarding", "ok", f"Completed {steps_completed} onboarding step(s) after async setup -> {final_url}", url=final_url)
                return {
                    "detected": True,
                    "status": "completed",
                    "steps_completed": steps_completed,
                    "fields_filled": all_filled,
                    "final_url": final_url,
                }

        fp = str(ob.get("fingerprint") or "")
        retry_suffix = ""
        if fp and fp == last_fp:
            stagnant_streak += 1
            # On first stagnation, if a manual-description fallback button exists (e.g. "Tự kể vài dòng" / "Enter manually"), try it!
            manual_btns = [b for b in (ob.get("manual_fallback_buttons") or []) if not b.get("disabled")]
            if stagnant_streak == 1 and manual_btns:
                driver.click_selector(manual_btns[0]["selector"])
                pace(0.8)
                driver.wait_settled(idle_ms=700, max_wait=5.0)
                record("onboarding", f"step_{step_idx}_manual_fallback", "ok", f"Switched to manual onboarding entry via {manual_btns[0].get('text')!r}", url=final_url)
                last_fp = ""
                stagnant_streak = 0
                continue
            if stagnant_streak >= 2:
                # Try skip button once as escape hatch before stopping cleanly
                skips = [b for b in (ob.get("skip_buttons") or []) if not b.get("disabled")]
                if skips:
                    driver.click_selector(skips[0]["selector"])
                    pace(0.9)
                    driver.wait_settled(idle_ms=700, max_wait=5.0)
                    post_skip = _inspect_ob()
                    if not post_skip.get("detected"):
                        steps_completed += 1
                        final_url = str(post_skip.get("url") or final_url)
                        record("onboarding", f"step_{step_idx}_skip_escape", "ok", f"Skipped stagnant step -> {final_url}", url=final_url)
                        return {
                            "detected": True,
                            "status": "completed",
                            "steps_completed": steps_completed,
                            "fields_filled": all_filled,
                            "final_url": final_url,
                        }
                record(
                    "onboarding",
                    f"step_{step_idx}_stagnant",
                    "warn",
                    f"Onboarding step did not advance after retry at {final_url} (headings={ob.get('headings')})",
                    url=final_url,
                )
                break
            retry_suffix = str(int(time.time()))[-3:]
        else:
            stagnant_streak = 0
        last_fp = fp

        # Hard Guard 1: NEVER bypass CAPTCHA during onboarding
        if ob.get("has_captcha"):
            shot(driver, f"onboarding_step_{step_idx}_captcha")
            add_blocker("captcha_on_onboarding", f"CAPTCHA detected during onboarding at {final_url}; never bypassed.")
            record("onboarding", f"step_{step_idx}_captcha", "blocked", f"Stopped cleanly at CAPTCHA ({final_url})", url=final_url)
            return {
                "detected": True,
                "status": "blocked_captcha",
                "steps_completed": steps_completed,
                "fields_filled": all_filled,
                "final_url": final_url,
            }

        # Hard Guard 2: Paywall / credit card step -> prefer Free/Skip, NEVER enter payment details!
        if ob.get("is_paywall"):
            free_btns = [b for b in (ob.get("free_plan_buttons") or []) if not b.get("disabled")]
            skip_btns = [b for b in (ob.get("skip_buttons") or []) if not b.get("disabled")]
            escape_btn = free_btns[0] if free_btns else (skip_btns[0] if skip_btns else None)
            if escape_btn:
                driver.click_selector(escape_btn["selector"])
                steps_completed += 1
                pace(1.0)
                driver.wait_settled(idle_ms=800, max_wait=6.0)
                record("onboarding", f"step_{step_idx}_free_or_skip", "ok", f"Bypassed paid tier cleanly via {escape_btn.get('text')!r}", url=final_url)
                continue
            shot(driver, f"onboarding_step_{step_idx}_paywall")
            add_blocker("onboarding_paywall", f"Mandatory payment/credit-card paywall encountered during onboarding at {final_url}.")
            record("onboarding", f"step_{step_idx}_paywall", "blocked", f"Stopped cleanly at paywall ({final_url})", url=final_url)
            return {
                "detected": True,
                "status": "blocked_paywall",
                "steps_completed": steps_completed,
                "fields_filled": all_filled,
                "final_url": final_url,
            }

        # Smart Optional-Step Skip: Invite Teammates or External Integrations when a Skip button exists
        skip_btns = [b for b in (ob.get("skip_buttons") or []) if not b.get("disabled")]
        non_invite_fields = [f for f in (ob.get("fields") or []) if f.get("role") != "invite_email"]
        if (ob.get("is_invite_step") or ob.get("is_connect_step")) and skip_btns and not non_invite_fields:
            driver.click_selector(skip_btns[0]["selector"])
            steps_completed += 1
            pace(0.9)
            driver.wait_settled(idle_ms=700, max_wait=5.0)
            shot(driver, f"onboarding_step_{step_idx}_skipped")
            record("onboarding", f"step_{step_idx}_skip_optional", "ok", f"Skipped optional invite/connect step ({skip_btns[0].get('text')!r})", url=final_url)
            continue

        step_actions: list[str] = []

        # 1. Fill text / URL / number / date / textarea inputs
        visible_fields = ob.get("fields") or []
        has_non_social_field = any(str(f.get("role") or "") not in ("invite_email", "social_url") for f in visible_fields)
        for fld in visible_fields:
            role = str(fld.get("role") or "generic_text")
            if role == "invite_email":
                continue
            if role == "social_url":
                explicit_social = str(profile.get("social_url") or "").strip()
                if not explicit_social and not fld.get("required") and has_non_social_field:
                    continue
                val = explicit_social or str(profile.get("social_url_fallback") or "https://facebook.com/onlydict")
            else:
                val = _value_for_field(fld, profile, retry_suffix=retry_suffix)
            cur_val = str(fld.get("current_value") or "").strip()
            if cur_val and not retry_suffix:
                continue
            sel = str(fld.get("selector") or "")
            if not sel:
                continue
            res = driver.fill_selector(sel, val)
            if res.get("ok"):
                step_actions.append(f"fill:{role}")
                all_filled.append(role)
                pace(0.25)

        # 2. Select native <select> dropdowns
        for sel_info in ob.get("selects") or []:
            if not sel_info.get("needs_selection") and not retry_suffix:
                continue
            opt = _pick_best_option(sel_info.get("options") or [], role=str(sel_info.get("role") or ""))
            if not opt:
                continue
            selector = str(sel_info.get("selector") or "")
            if hasattr(driver, "select_option"):
                res = driver.select_option(selector, str(opt["value"]))
            else:
                res = driver.fill_selector(selector, str(opt["value"]))
            if isinstance(res, dict) and res.get("ok"):
                step_actions.append(f"select:{sel_info.get('role') or 'dropdown'}={opt.get('text', '')[:24]}")
                all_filled.append(f"select:{sel_info.get('role') or 'dropdown'}")
                pace(0.25)

        # 3. Select custom ARIA comboboxes / Radix-Shadcn dropdowns
        for cb in ob.get("comboboxes") or []:
            if not cb.get("needs_selection") and not retry_suffix:
                continue
            sel = str(cb.get("selector") or "")
            if not sel:
                continue
            click_res = driver.click_selector(sel)
            if not click_res.get("ok"):
                continue
            pace(0.4)
            try:
                opts = driver.eval_js(INSPECT_OPEN_LISTBOX_OPTIONS_JS, timeout=6.0)
            except Exception:
                opts = []
            if isinstance(opts, list) and opts:
                chosen = _pick_best_option(opts, role=str(cb.get("role") or ""))
                if chosen and "x" in chosen and "y" in chosen and hasattr(driver, "click_at"):
                    driver.click_at(chosen["x"], chosen["y"])
                    step_actions.append(f"combobox:{chosen.get('text', '')[:24]}")
                    all_filled.append("combobox")
                    pace(0.3)
            else:
                if hasattr(driver, "press_key"):
                    driver.press_key("Escape")

        # 4. Select unchecked radio groups
        for grp in ob.get("radio_groups") or []:
            if grp.get("has_selected"):
                continue
            chosen = _pick_best_option(grp.get("options") or [])
            if chosen and chosen.get("selector"):
                res = driver.click_selector(chosen["selector"])
                if res.get("ok"):
                    step_actions.append(f"radio:{chosen.get('label', '')[:24]}")
                    all_filled.append("radio")
                    pace(0.25)

        # 5. Check terms checkboxes (and first required unchecked checkbox)
        for chk in ob.get("checkboxes") or []:
            if chk.get("checked"):
                continue
            if chk.get("is_terms") or chk.get("required"):
                res = driver.set_checkbox(chk["selector"], True)
                if res.get("ok"):
                    step_actions.append("checkbox:terms" if chk.get("is_terms") else "checkbox:required")
                    all_filled.append("checkbox")
                    pace(0.2)

        # 6. Click 1 safe choice card in any unselected choice group
        auto_advanced = False
        for cg in ob.get("choice_groups") or []:
            if cg.get("has_selected"):
                continue
            chosen = _pick_best_option(cg.get("options") or [])
            if chosen and chosen.get("selector"):
                res = driver.click_selector(chosen["selector"])
                if res.get("ok"):
                    step_actions.append(f"card:{chosen.get('text', '')[:24]}")
                    all_filled.append("choice_card")
                    pace(0.45)
                    # Some wizards auto-advance immediately upon clicking a choice card;
                    # distinguish true step transitions from in-place card selection highlights.
                    try:
                        mid = _inspect_ob()
                        exited_ob = not mid.get("detected")
                        path_changed = str(mid.get("pathname") or "") != str(ob.get("pathname") or "")
                        headings_changed = (mid.get("headings") or [])[:2] != (ob.get("headings") or [])[:2]
                        replaced_group = (
                            str(mid.get("fingerprint") or "") != fp
                            and not any(g.get("has_selected") for g in (mid.get("choice_groups") or []))
                        )
                        if exited_ob or path_changed or headings_changed or replaced_group:
                            auto_advanced = True
                            break
                    except Exception:
                        pass

        if auto_advanced:
            steps_completed += 1
            shot(driver, f"onboarding_step_{step_idx}_auto_advanced")
            record("onboarding", f"step_{step_idx}", "ok", f"Filled {step_actions} (auto-advanced)", url=final_url)
            continue

        # 7. Re-inspect to see if primary advance button is now enabled, then advance!
        try:
            post_fill = _inspect_ob()
        except Exception:
            post_fill = ob
        if not post_fill.get("detected"):
            steps_completed += 1
            final_url = str(post_fill.get("url") or final_url)
            record("onboarding", f"step_{step_idx}", "ok", f"Filled {step_actions} -> exited onboarding at {final_url}", url=final_url)
            return {
                "detected": True,
                "status": "completed",
                "steps_completed": steps_completed,
                "fields_filled": all_filled,
                "final_url": final_url,
            }

        adv_btns = [b for b in (post_fill.get("advance_buttons") or []) if not b.get("disabled")]
        free_btns = [b for b in (post_fill.get("free_plan_buttons") or []) if not b.get("disabled")]
        skip_btns_now = [b for b in (post_fill.get("skip_buttons") or []) if not b.get("disabled")]

        # If advance button is still disabled & there's an unchecked checkbox (e.g. interest pick), check one!
        if not adv_btns and any(not c.get("checked") for c in (post_fill.get("checkboxes") or [])):
            first_chk = next(c for c in (post_fill.get("checkboxes") or []) if not c.get("checked"))
            driver.set_checkbox(first_chk["selector"], True)
            step_actions.append("checkbox:fallback")
            pace(0.35)
            post_fill = _inspect_ob()
            adv_btns = [b for b in (post_fill.get("advance_buttons") or []) if not b.get("disabled")]

        target_btn = adv_btns[0] if adv_btns else (free_btns[0] if free_btns else (skip_btns_now[0] if skip_btns_now else None))
        shot(driver, f"onboarding_step_{step_idx}_filled")

        if target_btn:
            driver.click_selector(target_btn["selector"])
            action_desc = f"clicked:{target_btn.get('text', '')!r}"
        elif step_actions and hasattr(driver, "press_key"):
            driver.press_key("Enter")
            action_desc = "pressed_enter"
        else:
            record(
                "onboarding",
                f"step_{step_idx}_no_action",
                "warn",
                f"No enabled Continue/Skip button found on onboarding step at {final_url}",
                url=final_url,
            )
            break

        steps_completed += 1
        pace(1.2)
        driver.wait_settled(idle_ms=1000, max_wait=8.0)
        # If submitting triggered an AI streaming/crawling spinner, wait for it to settle before moving to the next step
        try:
            after_submit = _inspect_ob()
            if after_submit.get("detected") and (after_submit.get("is_loading") or after_submit.get("has_active_spinner")):
                wait_deadline = time.monotonic() + 55.0
                for _poll in range(26):
                    pace(2.0)
                    driver.wait_settled(idle_ms=900, max_wait=3.0)
                    after_submit = _inspect_ob()
                    if not after_submit.get("detected") or (not after_submit.get("is_loading") and not after_submit.get("has_active_spinner")) or time.monotonic() >= wait_deadline:
                        break
        except Exception:
            pass
        record(
            "onboarding",
            f"step_{step_idx}",
            "ok",
            f"Completed onboarding step #{step_idx}: actions={step_actions}, submit={action_desc}",
            url=final_url,
        )

    # Final check after loop
    try:
        end_ob = _inspect_ob()
        final_url = str(end_ob.get("url") or final_url)
        done = not bool(end_ob.get("detected"))
    except Exception:
        done = False

    if done and detected_any:
        shot(driver, "onboarding_completed")
        record("onboarding", "complete_onboarding", "ok", f"Completed {steps_completed} onboarding step(s); arrived at {final_url}", url=final_url)
        return {
            "detected": True,
            "status": "completed",
            "steps_completed": steps_completed,
            "fields_filled": all_filled,
            "final_url": final_url,
        }

    if detected_any:
        shot(driver, "onboarding_incomplete")
        add_blocker(
            "onboarding_incomplete",
            f"Onboarding wizard did not finish automatically and is still open at {final_url} after {steps_completed} step(s).",
        )
        record(
            "onboarding",
            "onboarding_incomplete",
            "blocked",
            f"Still on onboarding wizard at {final_url} after {steps_completed} step(s).",
            url=final_url,
        )

    return {
        "detected": detected_any,
        "status": "partial" if detected_any else "not_needed",
        "steps_completed": steps_completed,
        "fields_filled": all_filled,
        "final_url": final_url,
    }
