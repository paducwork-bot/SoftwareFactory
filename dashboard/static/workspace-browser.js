// SoftwareFactory — Embedded Workspace Browser Preview (Antigravity & Codex Visual Review)
// Supports Fast Same-Origin Proxy (localhost) + Real Chrome CDP (external sites, SPAs, Chrome Extensions)
// with interactive Select & Comment element picker, numbered pins, and direct AI Chat integration.

import { apiJson as bpApi } from './api-json.js?v=1';

const VIEWPORT_PRESETS = [
  { id: 'responsive', label: 'Fit', w: 0, h: 0, title: 'Khớp khung nhìn hiện tại' },
  { id: 'desktop', label: 'Desktop', w: 1280, h: 800, title: 'Desktop 1280×800' },
  { id: 'tablet', label: 'Tablet', w: 768, h: 1024, title: 'Tablet 768×1024' },
  { id: 'mobile', label: 'Mobile', w: 390, h: 844, title: 'Mobile 390×844' },
  { id: 'extension', label: 'Ext', w: 400, h: 600, title: 'Chrome Extension Popup 400×600' },
];

const MIN_VP_W = 240;
const MAX_VP_W = 2560;
const MIN_VP_H = 240;
const MAX_VP_H = 2400;

function clampVpW(v) {
  return Math.max(MIN_VP_W, Math.min(MAX_VP_W, Math.round(Number(v) || 0)));
}

function clampVpH(v) {
  return Math.max(MIN_VP_H, Math.min(MAX_VP_H, Math.round(Number(v) || 0)));
}

const ICONS = {
  back: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m15 18-6-6 6-6"/></svg>',
  fwd: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m9 18 6-6-6-6"/></svg>',
  reload: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg>',
  target: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 3l7.07 16.97 2.51-7.39 7.39-2.51L3 3z"/><path d="M13 13l6 6"/></svg>',
  camera: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M14.5 4h-5L7 7H4a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2h-3l-2.5-3z"/><circle cx="12" cy="13" r="3"/></svg>',
  comment: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>',
  globe: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M2 12h20"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg>',
  puzzle: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M19.439 7.85c-.049.322.059.648.289.878l1.568 1.568c.47.47.706 1.087.706 1.704s-.235 1.233-.706 1.704l-1.611 1.611a.98.98 0 0 1-.837.276c-.47-.07-.802-.48-.968-.925a2.501 2.501 0 1 0-3.214 3.214c.446.166.855.497.925.968a.979.979 0 0 1-.276.837l-1.61 1.61a2.404 2.404 0 0 1-1.705.707 2.402 2.402 0 0 1-1.704-.706l-1.568-1.568a1.026 1.026 0 0 0-.877-.29c-.493.074-.84.504-1.02.968a2.5 2.5 0 1 1-3.237-3.237c.464-.18.894-.527.967-1.02a1.026 1.026 0 0 0-.289-.877l-1.568-1.568A2.402 2.402 0 0 1 1.998 12c0-.617.236-1.234.706-1.704L4.23 8.77c.24-.24.581-.353.917-.303.515.077.877.528 1.073 1.01a2.5 2.5 0 1 0 3.259-3.259c-.482-.196-.933-.558-1.01-1.073-.05-.336.062-.676.303-.917l1.525-1.525A2.402 2.402 0 0 1 12 1.998c.617 0 1.234.236 1.704.706l1.568 1.568c.23.23.556.338.877.29.493-.074.84-.504 1.02-.968a2.5 2.5 0 1 1 3.237 3.237c-.464.18-.894.527-.967 1.02Z"/></svg>',
  send: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><path d="m22 2-7 20-4-9-9-4Z"/><path d="M22 2 11 13"/></svg>',
  pin: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 17v5"/><path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z"/></svg>',
  close: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg>',
  external: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M7 17 17 7"/><path d="M7 7h10v10"/></svg>',
  trash: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/></svg>',
  stop: '<svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor"><rect x="5" y="5" width="14" height="14" rx="2"/></svg>',
};

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function loadPrefs(projectSlug) {
  try {
    const raw = localStorage.getItem(`sf_ws_browser_v1:${projectSlug || 'default'}`);
    if (raw) return JSON.parse(raw);
  } catch (_) {}
  return {};
}

function savePrefs(projectSlug, patch) {
  try {
    const cur = loadPrefs(projectSlug);
    localStorage.setItem(`sf_ws_browser_v1:${projectSlug || 'default'}`, JSON.stringify({ ...cur, ...patch }));
  } catch (_) {}
}

export function normalizeTargetUrl(raw) {
  const s = String(raw || '').trim();
  if (!s) return '';
  if (/^\d{4,5}$/.test(s)) return `http://127.0.0.1:${s}/`;
  if (/^:\d{4,5}(\/.*)?$/.test(s)) return `http://127.0.0.1${s}`;
  if (/^(localhost|127\.0\.0\.1)(:\d+)?(\/.*)?$/i.test(s)) return `http://${s}`;
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//.test(s) || s.startsWith('about:')) return s;
  return `https://${s}`;
}

function parseLocalPortInfo(urlStr) {
  try {
    const u = new URL(urlStr);
    if ((u.protocol === 'http:' || u.protocol === 'https:') && (u.hostname === '127.0.0.1' || u.hostname === 'localhost')) {
      const port = Number(u.port || (u.protocol === 'https:' ? 443 : 80));
      if (port >= 1024 && port <= 65535) {
        return {
          port,
          pathWithQuery: (u.pathname || '/') + (u.search || '') + (u.hash || ''),
        };
      }
    }
  } catch (_) {}
  return null;
}

function formatElementTagBadge(el) {
  if (!el) return '<element>';
  const tag = el.tag || 'div';
  if (el.id) return `<${tag}#${el.id}>`;
  if (el.classes && el.classes.length) return `<${tag}.${el.classes[0]}>`;
  return `<${tag}>`;
}

function formatStylesSummary(st) {
  if (!st || typeof st !== 'object') return '';
  const bits = [];
  if (st.display && st.display !== 'block') bits.push(`display:${st.display}`);
  if (st.color) bits.push(`color:${st.color}`);
  if (st.backgroundColor && st.backgroundColor !== 'rgba(0, 0, 0, 0)' && st.backgroundColor !== 'transparent') {
    bits.push(`bg:${st.backgroundColor}`);
  }
  if (st.fontSize) bits.push(`font:${st.fontSize}${st.fontWeight && st.fontWeight !== '400' ? ` ${st.fontWeight}` : ''}`);
  if (st.padding && st.padding !== '0px') bits.push(`padding:${st.padding}`);
  if (st.borderRadius && st.borderRadius !== '0px') bits.push(`radius:${st.borderRadius}`);
  return bits.join(' · ');
}

export function formatCommentsMarkdown(comments, { url = '', viewport = '' } = {}) {
  const list = Array.isArray(comments) ? comments : [];
  if (!list.length) return '';
  const headerUrl = url || list[0]?.element?.url || '';
  const vp = viewport || (list[0]?.element?.viewport ? `${list[0].element.viewport.width}×${list[0].element.viewport.height}` : '');
  const lines = [
    `### 🎯 UI Visual Review (${list.length} comment${list.length > 1 ? 's' : ''})`,
  ];
  if (headerUrl) lines.push(`- **URL**: \`${headerUrl}\``);
  if (vp) lines.push(`- **Viewport**: \`${vp}\``);
  lines.push('');

  list.forEach((c, idx) => {
    const el = c.element || {};
    const badge = formatElementTagBadge(el);
    const textHint = el.text ? ` — "${el.text.slice(0, 72)}"` : '';
    lines.push(`#### #${idx + 1} \`${badge}\`${textHint}`);
    lines.push(`- **Comment**: ${c.comment}`);
    if (el.selector) lines.push(`- **Selector**: \`${el.selector}\``);
    if (el.domPath && el.domPath !== el.selector) lines.push(`- **DOM Path**: \`${el.domPath}\``);
    if (el.component && (el.component.name || el.component.fileName)) {
      const compLoc = el.component.fileName
        ? ` (\`${el.component.fileName}${el.component.lineNumber ? `:${el.component.lineNumber}` : ''}\`)`
        : '';
      lines.push(`- **Component**: \`${el.component.name || 'Component'}\`${compLoc}`);
    }
    const dim = el.rect ? `${el.rect.width}×${el.rect.height}px` : '';
    const stSum = formatStylesSummary(el.styles);
    if (dim || stSum) {
      lines.push(`- **Layout & Styles**: ${[dim, stSum].filter(Boolean).join(' · ')}`);
    }
    if (el.outerHTML) {
      lines.push(`- **HTML**: \`${el.outerHTML.slice(0, 220)}\``);
    }
    lines.push('');
  });

  lines.push('Hãy kiểm tra và cập nhật giao diện theo các comment chi tiết ở trên.');
  return lines.join('\n');
}

export function mountWorkspaceBrowser(hostEl, {
  projectSlug,
  initialUrl = '',
  onInsertToChat = null,
  onSendToChat = null,
  onOpenFile = null,
  onTitleChange = null,
  onLog = null,
} = {}) {
  const prefs = loadPrefs(projectSlug);

  const st = {
    disposed: false,
    project: projectSlug || '',
    engine: prefs.engine === 'chrome' ? 'chrome' : 'fast',
    url: initialUrl || prefs.url || '',
    activePreviewOrigin: '',
    displayTitle: 'Browser Preview',
    viewportId: prefs.viewportId || 'responsive',
    customW: prefs.customW ? clampVpW(prefs.customW) : 0,
    customH: prefs.customH ? clampVpH(prefs.customH) : 0,
    selectMode: false,
    loading: false,
    statusMessage: '',
    ports: [],
    extensions: [],
    workspaceExtensions: [],
    loadedExtensions: [],
    chromeAvailable: true,
    hasPil: false,
    selectedExtension: prefs.selectedExtension || '',
    extMenuOpen: false,
    extReloadOnLoad: prefs.extReloadOnLoad !== false,
    extPersistentProfile: Boolean(prefs.extPersistentProfile),
    extCustomPath: prefs.extCustomPath || '',
    extView: null,
    extDockWidth: Math.max(280, Math.min(720, Number(prefs.extDockWidth) || 380)),
    cdpRunning: false,
    cdpMeta: null,
    cdpWidth: 1280,
    cdpHeight: 800,
    cdpHoverEl: null,
    cdpPinRects: {},
    comments: [],
    nextCommentSeq: 1,
    activeCommentId: '',
    drawerOpen: false,
    consoleOpen: false,
    consoleErrors: [],
    portsDropdownOpen: false,
    popover: null, // { element, anchorX, anchorY, draft, attachScreenshot, screenshotDataUrl, screenshotLoading }
  };

  let metaPollTimer = null;
  let streamAttachedSid = '';
  let extStreamAttachedVid = '';
  let lastSurfaceW = 0;
  let lastSurfaceH = 0;
  let hoverInFlight = false;
  let hoverPending = null;
  let hoverCooldownTimer = null;
  let wheelAccum = { dx: 0, dy: 0, x: 0, y: 0, has: false };
  let wheelTimer = null;
  let wheelInFlight = false;
  let pinSyncTimer = null;
  let activeResizeCleanup = null;
  let activePanCleanup = null;
  let activeSashCleanup = null;
  let spacePanActive = false;
  let navToken = 0;
  let streamRetryCount = 0;
  let streamRetryTimer = null;
  const MAX_STREAM_RETRIES = 8;

  const canvas = {
    tx: 0,
    ty: 0,
    scale: 1,
    initialized: false,
    userTouched: false,
  };

  hostEl.innerHTML = `
    <div class="vsc-bp-root">
      <!-- Primary Navigation & Inspector Bar -->
      <div class="vsc-bp-toolbar">
        <div class="vsc-bp-nav-group">
          <button type="button" class="vsc-bp-btn" data-bp-back title="Back">${ICONS.back}</button>
          <button type="button" class="vsc-bp-btn" data-bp-fwd title="Forward">${ICONS.fwd}</button>
          <button type="button" class="vsc-bp-btn" data-bp-reload title="Reload">${ICONS.reload}</button>
        </div>

        <div class="vsc-bp-url-wrap">
          <span class="vsc-bp-url-icon">${ICONS.globe}</span>
          <input type="text" class="vsc-bp-url-input" data-bp-url placeholder="Nhập localhost:3000, https://... hoặc chọn dev server..." autocomplete="off" spellcheck="false">
          <button type="button" class="vsc-bp-url-drop-btn" data-bp-ports-toggle title="Danh sách local dev server đang chạy">▾</button>
          <div class="vsc-bp-ports-menu" data-bp-ports-menu></div>
        </div>

        <!-- Chrome-style Pinned Extension Actions + Always-Visible Extensions Manager -->
        <div class="vsc-bp-ext-bar" data-bp-ext-bar>
          <div class="vsc-bp-ext-pinned" data-bp-ext-pinned></div>
          <button type="button" class="vsc-bp-ext-toggle-btn" data-bp-ext-toggle title="Chrome Extensions — Nạp & tương tác Extension ngay trên trang web thật">
            ${ICONS.puzzle}
            <span class="vsc-bp-ext-btn-lbl">Extensions</span>
            <span class="vsc-bp-ext-badge" data-bp-ext-badge style="display:none">0</span>
          </button>
          <div class="vsc-bp-ext-menu" data-bp-ext-menu></div>
        </div>

        <div class="vsc-bp-engine-seg" role="group" aria-label="Browser Engine">
          <button type="button" class="vsc-bp-seg-btn" data-bp-engine="fast" title="Fast Proxy (localhost, 0 RAM, 60fps)">Fast</button>
          <button type="button" class="vsc-bp-seg-btn" data-bp-engine="chrome" title="Real Chrome CDP (External URLs, SPA & Extensions)">Chrome</button>
        </div>

        <button type="button" class="vsc-bp-select-btn" data-bp-select title="Chọn phần tử trên trang để bình luận & gửi AI (Alt+C)">
          ${ICONS.target}
          <span>Select &amp; Comment</span>
        </button>
      </div>

      <!-- Secondary Device & Review Bar -->
      <div class="vsc-bp-subbar">
        <div class="vsc-bp-vp-group" data-bp-vp-group>
          ${VIEWPORT_PRESETS.map((v) => `
            <button type="button" class="vsc-bp-vp-btn" data-bp-vp="${v.id}" title="${esc(v.title)}">${esc(v.label)}</button>
          `).join('')}
        </div>

        <div class="vsc-bp-dim-box" data-bp-dim-box title="Kích thước khung xem (px) — nhập trực tiếp hoặc kéo viền khung">
          <input type="number" class="vsc-bp-dim-input" data-bp-dim-w min="${MIN_VP_W}" max="${MAX_VP_W}" step="10" aria-label="Chiều rộng viewport (px)" title="Chiều rộng (px) — Enter để áp dụng">
          <span class="vsc-bp-dim-sep">×</span>
          <input type="number" class="vsc-bp-dim-input" data-bp-dim-h min="${MIN_VP_H}" max="${MAX_VP_H}" step="10" aria-label="Chiều cao viewport (px)" title="Chiều dài/cao (px) — Enter để áp dụng">
        </div>

        <div class="vsc-bp-subbar-right">
          <span class="vsc-bp-status-pill" data-bp-status style="display:none"></span>
          <button type="button" class="vsc-bp-mini-btn danger" data-bp-cdp-stop style="display:none" title="Dừng phiên Chrome để giải phóng RAM">${ICONS.stop} Stop Chrome</button>
          <button type="button" class="vsc-bp-mini-btn" data-bp-capture title="Chụp ảnh màn hình đính kèm vào AI Chat">${ICONS.camera}<span>Capture</span></button>
          <button type="button" class="vsc-bp-mini-btn" data-bp-console-btn title="Console Errors">⊗ <span data-bp-console-cnt>0</span></button>
          <button type="button" class="vsc-bp-mini-btn" data-bp-comments-btn title="Danh sách Comment đã ghim">${ICONS.comment} <span data-bp-comments-cnt>0</span></button>
          <button type="button" class="vsc-bp-mini-btn primary" data-bp-send-all-top style="display:none" title="Gửi toàn bộ comment đã ghim cho AI">${ICONS.send} <span>Send All</span></button>
        </div>
      </div>

      <!-- Main Body: Live Webpage Stage (Left) + Side-by-Side Extension Dock (Right) -->
      <div class="vsc-bp-body" data-bp-body>
        <!-- Stage (Launcher / Infinite Pan-Zoom Canvas + Popover + Console Popout) -->
        <div class="vsc-bp-stage" data-bp-stage>
          <div class="vsc-bp-launcher" data-bp-launcher></div>

          <div class="vsc-bp-canvas-layer" data-bp-canvas-layer style="display:none">
            <div class="vsc-bp-frame-wrap" data-bp-frame-wrap style="display:none">
              <div class="vsc-bp-frame-inner">
                <iframe class="vsc-bp-iframe" data-bp-iframe sandbox="allow-same-origin allow-scripts allow-forms allow-popups allow-modals allow-downloads"></iframe>
              </div>
              <div class="vsc-bp-rh vsc-bp-rh-w" data-bp-rh="w" data-bp-rh-target="fast" title="Kéo cạnh trái để chỉnh rộng/hẹp (nhấp đúp để khớp chiều rộng)"></div>
              <div class="vsc-bp-rh vsc-bp-rh-e" data-bp-rh="e" data-bp-rh-target="fast" title="Kéo cạnh phải để chỉnh rộng/hẹp (nhấp đúp để khớp chiều rộng)"></div>
              <div class="vsc-bp-rh vsc-bp-rh-s" data-bp-rh="s" data-bp-rh-target="fast" title="Kéo cạnh dưới để chỉnh dài/ngắn (nhấp đúp để khớp chiều cao)"></div>
              <div class="vsc-bp-rh vsc-bp-rh-se" data-bp-rh="se" data-bp-rh-target="fast" title="Kéo góc để chỉnh đồng thời rộng × dài (nhấp đúp để Fit)"></div>
            </div>

            <div class="vsc-bp-cdp-shell" data-bp-cdp-shell style="display:none">
              <div class="vsc-bp-cdp-surface" data-bp-cdp-surface>
                <img class="vsc-bp-stream-img" data-bp-stream-img alt="Live Chrome Preview" draggable="false">
                <div class="vsc-bp-cdp-overlay" data-bp-cdp-overlay tabindex="0">
                  <div class="vsc-bp-cdp-hover-box" data-bp-cdp-hover-box></div>
                  <div class="vsc-bp-cdp-hover-badge" data-bp-cdp-hover-badge></div>
                  <div class="vsc-bp-cdp-pins" data-bp-cdp-pins></div>
                </div>
              </div>
              <div class="vsc-bp-rh vsc-bp-rh-w" data-bp-rh="w" data-bp-rh-target="cdp" title="Kéo cạnh trái để chỉnh rộng/hẹp (nhấp đúp để khớp chiều rộng)"></div>
              <div class="vsc-bp-rh vsc-bp-rh-e" data-bp-rh="e" data-bp-rh-target="cdp" title="Kéo cạnh phải để chỉnh rộng/hẹp (nhấp đúp để khớp chiều rộng)"></div>
              <div class="vsc-bp-rh vsc-bp-rh-s" data-bp-rh="s" data-bp-rh-target="cdp" title="Kéo cạnh dưới để chỉnh dài/ngắn (nhấp đúp để khớp chiều cao)"></div>
              <div class="vsc-bp-rh vsc-bp-rh-se" data-bp-rh="se" data-bp-rh-target="cdp" title="Kéo góc để chỉnh đồng thời rộng × dài (nhấp đúp để Fit)"></div>
            </div>
          </div>

          <!-- Floating Canvas Pan/Zoom Toolbar (giống Feature Map) -->
          <div class="vsc-bp-canvas-tb" data-bp-canvas-tb style="display:none">
            <button type="button" class="vsc-bp-ctb-btn" data-bp-zoom-out title="Thu nhỏ">−</button>
            <button type="button" class="vsc-bp-ctb-btn vsc-bp-ctb-val" data-bp-zoom-reset title="Đặt về 100% và căn giữa">100%</button>
            <button type="button" class="vsc-bp-ctb-btn" data-bp-zoom-in title="Phóng to">+</button>
            <span class="vsc-bp-ctb-sep"></span>
            <button type="button" class="vsc-bp-ctb-btn" data-bp-zoom-fit title="Căn vừa khung nhìn (hoặc nhấp đúp nền chấm bi)">Fit</button>
          </div>

          <!-- Floating Inline Comment Popover -->
          <div class="vsc-bp-popover" data-bp-popover style="display:none"></div>

          <!-- Console Errors Popout -->
          <div class="vsc-bp-console-pop" data-bp-console-pop style="display:none"></div>
        </div>

        <!-- Side-by-Side Live Extension Dock (Side Panel / Popup / Options) -->
        <aside class="vsc-bp-ext-dock" data-bp-ext-dock style="display:none">
          <div class="vsc-bp-ext-dock-sash" data-bp-ext-dock-sash title="Kéo để chỉnh chiều rộng khung Extension"></div>
          <div class="vsc-bp-ext-dock-head">
            <div class="vsc-bp-ext-dock-title">
              <span class="vsc-bp-ext-ic">${ICONS.puzzle}</span>
              <strong data-bp-ext-dock-name>Extension</strong>
              <span class="vsc-bp-tag" data-bp-ext-dock-kind>Side Panel</span>
            </div>
            <div class="vsc-bp-ext-dock-actions">
              <button type="button" class="vsc-bp-icon-xs" data-bp-ext-dock-reload title="Tải lại giao diện Extension">${ICONS.reload}</button>
              <button type="button" class="vsc-bp-icon-xs" data-bp-ext-dock-tab title="Mở toàn màn hình (thay tab chính)">${ICONS.external}</button>
              <button type="button" class="vsc-bp-icon-xs" data-bp-ext-dock-close title="Đóng khung Extension">${ICONS.close}</button>
            </div>
          </div>
          <div class="vsc-bp-ext-dock-body" data-bp-ext-dock-body>
            <div class="vsc-bp-ext-dock-surface" data-bp-ext-dock-surface>
              <img class="vsc-bp-ext-stream-img" data-bp-ext-stream-img alt="Live Extension View" draggable="false">
              <div class="vsc-bp-ext-overlay" data-bp-ext-overlay tabindex="0"></div>
            </div>
          </div>
        </aside>
      </div>

      <!-- Live Viewport Resize HUD -->
      <div class="vsc-bp-resize-hud" data-bp-resize-hud style="display:none"></div>

      <!-- Collapsible Comments Review Drawer -->
      <div class="vsc-bp-drawer" data-bp-drawer style="display:none"></div>
    </div>
  `;

  const el = {
    urlInput: hostEl.querySelector('[data-bp-url]'),
    portsToggle: hostEl.querySelector('[data-bp-ports-toggle]'),
    portsMenu: hostEl.querySelector('[data-bp-ports-menu]'),
    selectBtn: hostEl.querySelector('[data-bp-select]'),
    statusPill: hostEl.querySelector('[data-bp-status]'),
    cdpStopBtn: hostEl.querySelector('[data-bp-cdp-stop]'),
    captureBtn: hostEl.querySelector('[data-bp-capture]'),
    consoleBtn: hostEl.querySelector('[data-bp-console-btn]'),
    consoleCnt: hostEl.querySelector('[data-bp-console-cnt]'),
    commentsBtn: hostEl.querySelector('[data-bp-comments-btn]'),
    commentsCnt: hostEl.querySelector('[data-bp-comments-cnt]'),
    sendAllTop: hostEl.querySelector('[data-bp-send-all-top]'),
    extBar: hostEl.querySelector('[data-bp-ext-bar]'),
    extPinned: hostEl.querySelector('[data-bp-ext-pinned]'),
    extToggle: hostEl.querySelector('[data-bp-ext-toggle]'),
    extBadge: hostEl.querySelector('[data-bp-ext-badge]'),
    extMenu: hostEl.querySelector('[data-bp-ext-menu]'),
    body: hostEl.querySelector('[data-bp-body]'),
    stage: hostEl.querySelector('[data-bp-stage]'),
    extDock: hostEl.querySelector('[data-bp-ext-dock]'),
    extDockSash: hostEl.querySelector('[data-bp-ext-dock-sash]'),
    extDockName: hostEl.querySelector('[data-bp-ext-dock-name]'),
    extDockKind: hostEl.querySelector('[data-bp-ext-dock-kind]'),
    extDockReload: hostEl.querySelector('[data-bp-ext-dock-reload]'),
    extDockTab: hostEl.querySelector('[data-bp-ext-dock-tab]'),
    extDockClose: hostEl.querySelector('[data-bp-ext-dock-close]'),
    extDockBody: hostEl.querySelector('[data-bp-ext-dock-body]'),
    extDockSurface: hostEl.querySelector('[data-bp-ext-dock-surface]'),
    extStreamImg: hostEl.querySelector('[data-bp-ext-stream-img]'),
    extOverlay: hostEl.querySelector('[data-bp-ext-overlay]'),
    launcher: hostEl.querySelector('[data-bp-launcher]'),
    canvasLayer: hostEl.querySelector('[data-bp-canvas-layer]'),
    canvasTb: hostEl.querySelector('[data-bp-canvas-tb]'),
    zoomOutBtn: hostEl.querySelector('[data-bp-zoom-out]'),
    zoomResetBtn: hostEl.querySelector('[data-bp-zoom-reset]'),
    zoomInBtn: hostEl.querySelector('[data-bp-zoom-in]'),
    zoomFitBtn: hostEl.querySelector('[data-bp-zoom-fit]'),
    frameWrap: hostEl.querySelector('[data-bp-frame-wrap]'),
    iframe: hostEl.querySelector('[data-bp-iframe]'),
    cdpShell: hostEl.querySelector('[data-bp-cdp-shell]'),
    cdpSurface: hostEl.querySelector('[data-bp-cdp-surface]'),
    streamImg: hostEl.querySelector('[data-bp-stream-img]'),
    cdpOverlay: hostEl.querySelector('[data-bp-cdp-overlay]'),
    cdpHoverBox: hostEl.querySelector('[data-bp-cdp-hover-box]'),
    cdpHoverBadge: hostEl.querySelector('[data-bp-cdp-hover-badge]'),
    cdpPins: hostEl.querySelector('[data-bp-cdp-pins]'),
    dimBox: hostEl.querySelector('[data-bp-dim-box]'),
    dimW: hostEl.querySelector('[data-bp-dim-w]'),
    dimH: hostEl.querySelector('[data-bp-dim-h]'),
    resizeHud: hostEl.querySelector('[data-bp-resize-hud]'),
    popover: hostEl.querySelector('[data-bp-popover]'),
    consolePop: hostEl.querySelector('[data-bp-console-pop]'),
    drawer: hostEl.querySelector('[data-bp-drawer]'),
  };

  function log(msg) {
    if (typeof onLog === 'function') onLog('preview', msg);
  }

  function setStatus(msg, tone = '') {
    st.statusMessage = msg || '';
    if (!msg) {
      el.statusPill.style.display = 'none';
      return;
    }
    el.statusPill.style.display = '';
    el.statusPill.textContent = msg;
    el.statusPill.dataset.tone = tone;
  }

  function getActiveViewport() {
    if (st.viewportId === 'custom' && st.customW > 0 && st.customH > 0) {
      return { w: clampVpW(st.customW), h: clampVpH(st.customH), isResponsive: false, isCustom: true };
    }
    const preset = VIEWPORT_PRESETS.find((v) => v.id === st.viewportId) || VIEWPORT_PRESETS[0];
    if (preset.w > 0 && preset.h > 0) {
      return { w: preset.w, h: preset.h, isResponsive: false, isCustom: false };
    }
    const sr = el.stage.getBoundingClientRect();
    const pad = st.engine === 'chrome' ? 24 : 0;
    return {
      w: Math.max(320, Math.min(1920, Math.round((sr.width || 1100) - pad))),
      h: Math.max(240, Math.min(1440, Math.round((sr.height || 720) - pad))),
      isResponsive: true,
      isCustom: false,
    };
  }

  function syncDimInputs(overrideW = null, overrideH = null) {
    const vp = getActiveViewport();
    const w = overrideW != null ? Math.round(overrideW) : vp.w;
    const h = overrideH != null ? Math.round(overrideH) : vp.h;
    if (el.dimW && document.activeElement !== el.dimW) el.dimW.value = String(w);
    if (el.dimH && document.activeElement !== el.dimH) el.dimH.value = String(h);
    el.dimBox?.classList.toggle('is-custom', st.viewportId === 'custom');
    el.dimBox?.classList.toggle('is-fit', vp.isResponsive);
  }

  async function applyCdpViewport(w, h) {
    if (st.engine !== 'chrome' || !st.cdpRunning) return;
    const tw = clampVpW(w);
    const th = clampVpH(h);
    try {
      const { data } = await bpApi('/api/preview/cdp/viewport', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ width: tw, height: th }),
      });
      st.cdpWidth = data?.width || tw;
      st.cdpHeight = data?.height || th;
      if (st.viewportId === 'custom') {
        st.customW = st.cdpWidth;
        st.customH = st.cdpHeight;
        savePrefs(st.project, { viewportId: 'custom', customW: st.customW, customH: st.customH });
      }
      lastSurfaceW = 0;
      lastSurfaceH = 0;
      syncCdpSurfaceScale();
      syncDimInputs();
    } catch (_) {}
  }

  async function setCustomViewport(w, h, { commitCdp = true, refit = false } = {}) {
    const wasCanvas = isCanvasActive();
    st.viewportId = 'custom';
    st.customW = clampVpW(w);
    st.customH = clampVpH(h);
    savePrefs(st.project, { viewportId: 'custom', customW: st.customW, customH: st.customH });
    syncToolbarUi();
    applyViewportGeometry({ refit: refit || !wasCanvas });
    if (commitCdp && st.engine === 'chrome' && st.cdpRunning) {
      await applyCdpViewport(st.customW, st.customH);
    }
  }

  // ── Infinite Canvas Pan & Zoom (Feature Map / Figma style) ───

  function isCanvasActive() {
    if (!st.url) return false;
    const vp = getActiveViewport();
    return !vp.isResponsive;
  }

  function getCanvasContentSize() {
    if (st.engine === 'chrome' && st.cdpRunning) {
      return { w: st.cdpWidth || 1280, h: st.cdpHeight || 800 };
    }
    const vp = getActiveViewport();
    return { w: vp.w, h: vp.h };
  }

  function applyCanvasTransform() {
    if (!isCanvasActive()) {
      el.canvasLayer.style.transform = '';
      el.canvasLayer.style.removeProperty('--bp-inv-scale');
      el.stage.style.backgroundSize = '';
      el.stage.style.backgroundPosition = '';
      return;
    }
    const { tx, ty, scale } = canvas;
    el.canvasLayer.style.transform = `translate(${tx}px, ${ty}px) scale(${scale})`;
    el.canvasLayer.style.setProperty('--bp-inv-scale', String(1 / Math.max(0.25, scale)));
    const gridStep = Math.max(10, Math.min(48, 20 * scale));
    const bx = ((tx % gridStep) + gridStep) % gridStep;
    const by = ((ty % gridStep) + gridStep) % gridStep;
    el.stage.style.backgroundSize = `${gridStep}px ${gridStep}px`;
    el.stage.style.backgroundPosition = `${bx}px ${by}px`;
    if (el.zoomResetBtn) el.zoomResetBtn.textContent = `${Math.round(scale * 100)}%`;
  }

  function fitCanvasView() {
    if (!isCanvasActive()) return;
    const sr = el.stage.getBoundingClientRect();
    const stageW = sr.width || el.stage.clientWidth || 800;
    const stageH = sr.height || el.stage.clientHeight || 600;
    const { w, h } = getCanvasContentSize();
    const padX = 48;
    const padTop = 26;
    const padBottom = 56;
    const availW = Math.max(120, stageW - padX * 2);
    const availH = Math.max(120, stageH - padTop - padBottom);
    const scale = Math.max(0.25, Math.min(1, Math.min(availW / Math.max(1, w), availH / Math.max(1, h))));
    canvas.scale = scale;
    canvas.tx = Math.round((stageW - w * scale) / 2);
    canvas.ty = Math.round(padTop + Math.max(0, (availH - h * scale) / 2));
    canvas.initialized = true;
    canvas.userTouched = false;
    applyCanvasTransform();
  }

  function resetCanvasZoom() {
    if (!isCanvasActive()) return;
    const sr = el.stage.getBoundingClientRect();
    const stageW = sr.width || el.stage.clientWidth || 800;
    const stageH = sr.height || el.stage.clientHeight || 600;
    const { w, h } = getCanvasContentSize();
    canvas.scale = 1;
    canvas.tx = Math.round((stageW - w) / 2);
    canvas.ty = Math.round(Math.max(24, (stageH - h) / 2));
    canvas.initialized = true;
    canvas.userTouched = true;
    applyCanvasTransform();
  }

  function canvasZoomAt(newScale, cx, cy) {
    if (!isCanvasActive()) return;
    const clamped = Math.max(0.25, Math.min(2.5, newScale));
    const oldScale = canvas.scale || 1;
    if (Math.abs(clamped - oldScale) < 0.0005) return;
    const ax = cx != null ? cx : (el.stage.clientWidth / 2);
    const ay = cy != null ? cy : (el.stage.clientHeight / 2);
    canvas.tx = ax - (ax - canvas.tx) * (clamped / oldScale);
    canvas.ty = ay - (ay - canvas.ty) * (clamped / oldScale);
    canvas.scale = clamped;
    canvas.initialized = true;
    canvas.userTouched = true;
    applyCanvasTransform();
  }

  function canvasZoomBy(factor) {
    canvasZoomAt((canvas.scale || 1) * factor);
  }

  function setSpacePan(active) {
    const next = Boolean(active) && isCanvasActive();
    if (spacePanActive === next) return;
    spacePanActive = next;
    el.stage.classList.toggle('is-space-pan', spacePanActive);
  }

  function syncToolbarUi() {
    hostEl.querySelectorAll('[data-bp-engine]').forEach((b) => {
      b.classList.toggle('active', b.dataset.bpEngine === st.engine);
    });
    hostEl.querySelectorAll('[data-bp-vp]').forEach((b) => {
      b.classList.toggle('active', b.dataset.bpVp === st.viewportId);
    });
    el.selectBtn.classList.toggle('active', st.selectMode);
    el.cdpStopBtn.style.display = st.cdpRunning ? '' : 'none';
    el.consoleCnt.textContent = String(st.consoleErrors.length);
    el.consoleBtn.classList.toggle('has-err', st.consoleErrors.length > 0);
    el.consoleBtn.classList.toggle('active', st.consoleOpen);
    el.commentsCnt.textContent = String(st.comments.length);
    el.commentsBtn.classList.toggle('active', st.drawerOpen);
    el.commentsBtn.classList.toggle('has-items', st.comments.length > 0);
    el.sendAllTop.style.display = st.comments.length > 0 ? '' : 'none';
    el.sendAllTop.querySelector('span').textContent = `Send All (${st.comments.length})`;

    const loadedCount = st.loadedExtensions.length;
    el.extToggle.classList.toggle('active', st.extMenuOpen || loadedCount > 0);
    el.extBadge.style.display = loadedCount > 0 ? '' : 'none';
    el.extBadge.textContent = String(loadedCount);
    renderPinnedExtensions();

    if (st.url && document.activeElement !== el.urlInput) {
      el.urlInput.value = st.url;
    }
    el.cdpOverlay.classList.toggle('select-active', st.selectMode && st.engine === 'chrome');
    syncDimInputs();
  }

  function applyViewportGeometry({ refit = false } = {}) {
    const vp = getActiveViewport();
    const hasUrl = Boolean(st.url);
    const canvasMode = hasUrl && !vp.isResponsive;

    el.stage.classList.toggle('is-canvas', canvasMode);
    el.canvasLayer.style.display = hasUrl ? (canvasMode ? 'block' : 'flex') : 'none';
    el.canvasLayer.classList.toggle('is-fit', hasUrl && vp.isResponsive);
    el.canvasTb.style.display = canvasMode ? 'flex' : 'none';

    if (vp.isResponsive) {
      el.frameWrap.classList.add('is-fit');
      el.frameWrap.style.width = '';
      el.frameWrap.style.height = '';
    } else {
      el.frameWrap.classList.remove('is-fit');
      el.frameWrap.style.width = `${vp.w}px`;
      el.frameWrap.style.height = `${vp.h}px`;
    }
    el.cdpShell?.classList.toggle('is-fit', vp.isResponsive);

    if (st.engine === 'chrome' && st.cdpRunning) {
      syncCdpSurfaceScale();
    }

    if (canvasMode) {
      if (refit || !canvas.initialized || !canvas.userTouched) {
        fitCanvasView();
      } else {
        applyCanvasTransform();
      }
    } else {
      canvas.initialized = false;
      canvas.userTouched = false;
      setSpacePan(false);
      applyCanvasTransform();
    }
    syncDimInputs();
  }

  function syncCdpSurfaceScale() {
    if (activeResizeCleanup) return;
    const natW = st.cdpWidth || 1280;
    const natH = st.cdpHeight || 800;
    const vp = getActiveViewport();
    let dispW = natW;
    let dispH = natH;
    if (vp.isResponsive) {
      const sr = el.stage.getBoundingClientRect();
      const availW = Math.max(240, (sr.width || 800) - 24);
      const availH = Math.max(200, (sr.height || 600) - 24);
      const scale = Math.min(1, availW / natW, availH / natH);
      dispW = Math.round(natW * scale);
      dispH = Math.round(natH * scale);
    }
    if (dispW === lastSurfaceW && dispH === lastSurfaceH) return;
    lastSurfaceW = dispW;
    lastSurfaceH = dispH;
    el.cdpSurface.style.width = `${dispW}px`;
    el.cdpSurface.style.height = `${dispH}px`;
    el.streamImg.style.width = `${dispW}px`;
    el.streamImg.style.height = `${dispH}px`;
    if (st.comments.length) renderCdpPins();
  }

  function sendToIframe(type, payload = {}) {
    try {
      if (el.iframe && el.iframe.contentWindow && st.activePreviewOrigin) {
        el.iframe.contentWindow.postMessage(
          { target: 'sf-preview-inspector', type, payload },
          st.activePreviewOrigin
        );
      }
    } catch (_) {}
  }

  function syncIframePins() {
    sendToIframe('render-pins', {
      pins: st.comments.map((c, i) => ({
        id: c.id,
        index: i + 1,
        selector: c.element?.selector || '',
        pageRect: c.element?.pageRect || null,
        comment: c.comment,
      })),
      activeId: st.activeCommentId,
    });
  }

  function setSelectMode(enabled) {
    st.selectMode = Boolean(enabled);
    syncToolbarUi();
    if (st.engine === 'fast') {
      sendToIframe('set-mode', { selectMode: st.selectMode });
    } else {
      if (!st.selectMode) hideCdpHover();
    }
  }

  // ── Discovery (Local Ports & Project Extensions) ─────────────

  async function refreshDiscovery() {
    try {
      const q = st.project ? `?project=${encodeURIComponent(st.project)}` : '';
      const { data } = await bpApi(`/api/preview/ports${q}`);
      if (st.disposed || !data?.ok) return;
      st.ports = Array.isArray(data.ports) ? data.ports : [];
      st.extensions = Array.isArray(data.extensions) ? data.extensions : [];
      st.workspaceExtensions = Array.isArray(data.workspace_extensions) ? data.workspace_extensions : st.extensions;
      st.chromeAvailable = Boolean(data.chrome_available);
      st.hasPil = Boolean(data.has_pil);
      if (data.cdp && data.cdp.running) {
        st.cdpRunning = true;
        syncCdpMetaState(data.cdp);
      } else {
        st.loadedExtensions = [];
        st.extView = null;
        syncExtViewUi();
      }

      if (st.extensions.length) {
        if (!st.selectedExtension || !st.extensions.some((x) => x.path === st.selectedExtension)) {
          st.selectedExtension = st.extensions[0].path;
        }
      }
      renderPortsDropdown();
      renderExtensionsMenu();
      renderLauncher();
      syncToolbarUi();
    } catch (_) {}
  }

  function syncCdpMetaState(meta) {
    if (!meta || typeof meta !== 'object') return;
    st.cdpMeta = meta;
    st.cdpWidth = meta.width || st.cdpWidth || 1280;
    st.cdpHeight = meta.height || st.cdpHeight || 800;
    if (Array.isArray(meta.extensions)) {
      st.loadedExtensions = meta.extensions;
    }
    st.extView = (meta.ext_view && meta.ext_view.alive !== false) ? meta.ext_view : null;
    syncExtViewUi();
  }

  function renderPinnedExtensions() {
    if (!el.extPinned) return;
    if (!st.cdpRunning || !st.loadedExtensions.length) {
      el.extPinned.innerHTML = '';
      el.extPinned.style.display = 'none';
      return;
    }
    el.extPinned.style.display = 'inline-flex';
    el.extPinned.innerHTML = st.loadedExtensions.map((ext) => {
      const isOpen = Boolean(st.extView && st.extView.extension_id === ext.id);
      const modeHint = ext.side_panel ? 'Mở Side Panel cạnh trang web' : (ext.default_popup ? 'Mở Popup cạnh trang web' : 'Kích hoạt Action trên trang web');
      return `
        <button type="button" class="vsc-bp-ext-pin-btn ${isOpen ? 'active' : ''}" data-pin-ext-id="${esc(ext.id)}" title="${esc(ext.name)} — ${esc(modeHint)}">
          <span class="vsc-bp-ext-pin-dot"></span>
          <span>${esc(ext.name)}</span>
        </button>
      `;
    }).join('');

    el.extPinned.querySelectorAll('[data-pin-ext-id]').forEach((btn) => {
      btn.addEventListener('click', async (e) => {
        e.stopPropagation();
        const eid = btn.dataset.pinExtId;
        if (!eid) return;
        if (st.extView && st.extView.extension_id === eid) {
          await closeExtensionView();
        } else {
          await triggerExtensionAction(eid, 'action');
        }
      });
    });
  }

  function renderExtensionsMenu() {
    if (!el.extMenu) return;
    el.extMenu.classList.toggle('open', st.extMenuOpen);
    if (!st.extMenuOpen) return;

    const currentExts = st.workspaceExtensions.filter((e) => e.from_current_project);
    const otherExts = st.workspaceExtensions.filter((e) => !e.from_current_project);
    const hasRealPage = Boolean(st.url && !st.url.startsWith('chrome-extension://') && st.url !== 'about:blank');

    const renderDiscoverItem = (ext) => {
      const loaded = st.loadedExtensions.find((le) => le.abs_path === ext.abs_path);
      const caps = [
        ext.has_content_scripts ? 'Content Script' : '',
        ext.side_panel ? 'Side Panel' : '',
        ext.default_popup ? 'Popup' : '',
      ].filter(Boolean).join(' · ');
      return `
        <div class="vsc-bp-ext-row">
          <div class="vsc-bp-ext-row-main">
            <div class="vsc-bp-ext-row-title">
              <strong>${esc(ext.name)}</strong>
              ${ext.version ? `<span class="vsc-bp-ext-ver">v${esc(ext.version)}</span>` : ''}
              ${ext.is_built ? '<span class="vsc-bp-tag">built</span>' : ''}
              ${!ext.from_current_project && ext.project ? `<span class="vsc-bp-tag">${esc(ext.project)}</span>` : ''}
            </div>
            <div class="vsc-bp-ext-row-sub">${esc(ext.path)}${caps ? ` · ${esc(caps)}` : ''}</div>
          </div>
          <div class="vsc-bp-ext-row-acts">
            ${loaded ? `
              <button type="button" class="vsc-bp-mini-btn accent" data-ext-act-open="${esc(loaded.id)}" title="Mở giao diện extension cạnh trang web">Mở UI</button>
              <button type="button" class="vsc-bp-mini-btn" data-ext-act-reload="${esc(loaded.id)}" title="Nạp lại extension sau khi build">↻</button>
            ` : `
              <button type="button" class="vsc-bp-mini-btn primary" data-ext-pick-path="${esc(ext.abs_path || ext.path)}" data-ext-pick-proj="${esc(ext.project || st.project)}">+ Bật trên web</button>
            `}
          </div>
        </div>
      `;
    };

    const loadedHtml = st.loadedExtensions.length ? st.loadedExtensions.map((ext) => {
      const isOpen = Boolean(st.extView && st.extView.extension_id === ext.id);
      const primaryLabel = ext.side_panel ? 'Side Panel' : (ext.default_popup ? 'Popup' : 'Action');
      return `
        <div class="vsc-bp-ext-card ${isOpen ? 'is-open' : ''}">
          <div class="vsc-bp-ext-card-top">
            <span class="vsc-bp-ext-live-dot"></span>
            <strong class="vsc-bp-ext-card-name">${esc(ext.name)}</strong>
            ${ext.version ? `<span class="vsc-bp-ext-ver">v${esc(ext.version)}</span>` : ''}
            <span class="vsc-bp-ext-id" title="${esc(ext.id)}">${esc(ext.id.slice(0, 10))}…</span>
          </div>
          <div class="vsc-bp-ext-card-sub">
            ${ext.has_content_scripts ? '<span class="vsc-bp-tag">Content Script</span>' : ''}
            ${ext.side_panel ? '<span class="vsc-bp-tag">Side Panel</span>' : ''}
            ${ext.default_popup ? '<span class="vsc-bp-tag">Popup</span>' : ''}
            <span class="vsc-bp-ext-path-hint">${esc(ext.path)}</span>
          </div>
          <div class="vsc-bp-ext-card-btns">
            <button type="button" class="vsc-bp-mini-btn ${isOpen ? 'primary' : 'accent'}" data-ext-act-open="${esc(ext.id)}">
              ${isOpen ? `Đang mở ${esc(primaryLabel)}` : `Mở ${esc(primaryLabel)}`}
            </button>
            ${ext.options_page ? `<button type="button" class="vsc-bp-mini-btn" data-ext-act-options="${esc(ext.id)}">Options</button>` : ''}
            <button type="button" class="vsc-bp-mini-btn" data-ext-act-reload="${esc(ext.id)}" title="Nạp lại mã build mới nhất và reload trang web">↻ Reload</button>
            <button type="button" class="vsc-bp-mini-btn danger" data-ext-act-unload="${esc(ext.id)}" title="Gỡ extension khỏi phiên Chrome">✕ Gỡ</button>
          </div>
        </div>
      `;
    }).join('') : `
      <div class="vsc-bp-menu-empty">Chưa có extension nào đang nạp. Chọn extension bên dưới để chạy trực tiếp trên trang web thật.</div>
    `;

    el.extMenu.innerHTML = `
      <div class="vsc-bp-menu-head">
        <span>🧩 Chrome Extensions (${st.loadedExtensions.length} đang chạy)</span>
        <button type="button" class="vsc-bp-menu-refresh" data-ext-refresh>↻ Quét lại</button>
      </div>
      <div class="vsc-bp-ext-context">
        ${hasRealPage
          ? `Trang web đang test: <code>${esc(st.url.slice(0, 62))}</code> — Extension sẽ chạy &amp; mở cạnh trang này.`
          : `Chưa mở trang web nào. Khi bật extension, trình duyệt sẽ mở trang web thật kèm Side Panel / Popup cạnh bên để bạn test tương tác (bôi đen chữ, click, DOM).`}
      </div>

      <div class="vsc-bp-ext-sec-label">Đang chạy trong Chrome</div>
      <div class="vsc-bp-ext-list">${loadedHtml}</div>

      ${currentExts.length ? `
        <div class="vsc-bp-ext-sec-label">Phát hiện trong project hiện tại (${currentExts.length})</div>
        <div class="vsc-bp-ext-list">${currentExts.map(renderDiscoverItem).join('')}</div>
      ` : ''}

      ${otherExts.length ? `
        <div class="vsc-bp-ext-sec-label">Extensions từ project khác trong SoftwareFactory (${otherExts.length})</div>
        <div class="vsc-bp-ext-list">${otherExts.map(renderDiscoverItem).join('')}</div>
      ` : ''}

      <div class="vsc-bp-ext-sec-label">Load Unpacked thủ công (thư mục chứa manifest.json)</div>
      <div class="vsc-bp-ext-manual">
        <input type="text" class="vsc-bp-ext-manual-input" data-ext-manual-input value="${esc(st.extCustomPath)}" placeholder="VD: dist/chrome-mv3 hoặc /Volumes/WD_BLACK/..." spellcheck="false" autocomplete="off">
        <button type="button" class="vsc-bp-mini-btn primary" data-ext-manual-load>+ Load</button>
      </div>

      <div class="vsc-bp-ext-opts">
        <label class="vsc-bp-ext-chk">
          <input type="checkbox" data-ext-opt-reload ${st.extReloadOnLoad ? 'checked' : ''}>
          <span>Tự reload trang web sau khi nạp (kích hoạt content scripts)</span>
        </label>
        <label class="vsc-bp-ext-chk">
          <input type="checkbox" data-ext-opt-persist ${st.extPersistentProfile ? 'checked' : ''}>
          <span>Giữ dữ liệu profile Chrome trên WD_BLACK (storage &amp; đăng nhập)</span>
        </label>
      </div>
    `;

    el.extMenu.querySelector('[data-ext-refresh]')?.addEventListener('click', (e) => {
      e.stopPropagation();
      refreshDiscovery();
    });
    el.extMenu.querySelectorAll('[data-ext-pick-path]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        loadExtensionOnLiveWeb({
          extPath: btn.dataset.extPickPath,
          extProject: btn.dataset.extPickProj || st.project,
          openView: true,
        });
      });
    });
    el.extMenu.querySelectorAll('[data-ext-act-open]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        st.extMenuOpen = false;
        el.extMenu.classList.remove('open');
        triggerExtensionAction(btn.dataset.extActOpen, 'action');
      });
    });
    el.extMenu.querySelectorAll('[data-ext-act-options]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        st.extMenuOpen = false;
        el.extMenu.classList.remove('open');
        triggerExtensionAction(btn.dataset.extActOptions, 'options');
      });
    });
    el.extMenu.querySelectorAll('[data-ext-act-reload]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        reloadLoadedExtension(btn.dataset.extActReload);
      });
    });
    el.extMenu.querySelectorAll('[data-ext-act-unload]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        unloadLoadedExtension(btn.dataset.extActUnload);
      });
    });

    const manualInput = el.extMenu.querySelector('[data-ext-manual-input]');
    const doManualLoad = () => {
      const val = (manualInput?.value || '').trim();
      if (!val) {
        window.toast?.('⚠️ Nhập đường dẫn thư mục chứa manifest.json', 'var(--yellow)');
        return;
      }
      st.extCustomPath = val;
      savePrefs(st.project, { extCustomPath: val });
      loadExtensionOnLiveWeb({ extPath: val, extProject: st.project, openView: true });
    };
    manualInput?.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        doManualLoad();
      }
    });
    el.extMenu.querySelector('[data-ext-manual-load]')?.addEventListener('click', (e) => {
      e.stopPropagation();
      doManualLoad();
    });
    el.extMenu.querySelector('[data-ext-opt-reload]')?.addEventListener('change', (e) => {
      st.extReloadOnLoad = Boolean(e.target.checked);
      savePrefs(st.project, { extReloadOnLoad: st.extReloadOnLoad });
    });
    el.extMenu.querySelector('[data-ext-opt-persist]')?.addEventListener('change', (e) => {
      st.extPersistentProfile = Boolean(e.target.checked);
      savePrefs(st.project, { extPersistentProfile: st.extPersistentProfile });
      if (st.cdpRunning) {
        window.toast?.('ℹ️ Tùy chọn giữ profile sẽ áp dụng ở phiên Chrome tiếp theo (bấm Stop Chrome rồi mở lại).', 'var(--accent)');
      }
    });
  }

  function detachExtViewStream() {
    extStreamAttachedVid = '';
    if (el.extStreamImg && el.extStreamImg.getAttribute('src')) {
      el.extStreamImg.removeAttribute('src');
    }
  }

  function syncExtViewUi() {
    if (!el.extDock) return;
    const ev = st.extView;
    if (!st.cdpRunning || !ev || ev.alive === false) {
      detachExtViewStream();
      if (el.extDock.style.display !== 'none') {
        el.extDock.style.display = 'none';
        requestAnimationFrame(() => applyViewportGeometry());
      }
      renderPinnedExtensions();
      return;
    }

    const wasHidden = el.extDock.style.display === 'none';
    el.extDock.style.display = 'flex';
    el.extDock.style.width = `${st.extDockWidth}px`;
    el.extDockName.textContent = ev.extension_name || 'Extension';
    const kindLabels = { sidepanel: 'Side Panel', popup: 'Popup', options: 'Options', action: 'Extension' };
    el.extDockKind.textContent = kindLabels[ev.kind] || 'Extension';

    if (extStreamAttachedVid !== ev.view_id || !el.extStreamImg.getAttribute('src')) {
      extStreamAttachedVid = ev.view_id;
      el.extStreamImg.src = `/api/preview/cdp/extensions/view/stream?vid=${encodeURIComponent(ev.view_id)}&_=${Date.now()}`;
    }
    renderPinnedExtensions();
    if (wasHidden) {
      requestAnimationFrame(() => applyViewportGeometry());
    }
  }

  function renderPortsDropdown() {
    const portItems = st.ports.map((p) => `
      <button type="button" class="vsc-bp-port-item" data-pick-url="${esc(p.url)}">
        <span class="vsc-bp-port-dot"></span>
        <span class="vsc-bp-port-main">
          <strong>:${esc(p.port)}</strong>
          <span>${esc(p.title)}</span>
        </span>
        ${p.from_project ? '<span class="vsc-bp-tag">project</span>' : ''}
      </button>
    `).join('');

    const extItems = (st.workspaceExtensions.length ? st.workspaceExtensions : st.extensions).slice(0, 8).map((ext) => `
      <button type="button" class="vsc-bp-port-item" data-pick-ext="${esc(ext.abs_path || ext.path)}" data-pick-ext-proj="${esc(ext.project || st.project)}">
        <span>🧩</span>
        <span class="vsc-bp-port-main">
          <strong>${esc(ext.name)}</strong>
          <span>${esc(ext.path)} · MV${esc(ext.manifest_version)}${ext.project && !ext.from_current_project ? ` · ${esc(ext.project)}` : ''}</span>
        </span>
        <span class="vsc-bp-tag">Web + Ext</span>
      </button>
    `).join('');

    el.portsMenu.innerHTML = `
      <div class="vsc-bp-menu-head">
        <span>Local Dev Servers (${st.ports.length})</span>
        <button type="button" class="vsc-bp-menu-refresh" data-bp-refresh-ports>↻ Quét lại</button>
      </div>
      ${portItems || '<div class="vsc-bp-menu-empty">Chưa phát hiện local server nào đang chạy (vd: 3000, 5173, 8080).</div>'}
      ${extItems ? `<div class="vsc-bp-menu-head"><span>Project Chrome Extensions</span></div>${extItems}` : ''}
    `;

    el.portsMenu.classList.toggle('open', st.portsDropdownOpen);
    el.portsMenu.querySelector('[data-bp-refresh-ports]')?.addEventListener('click', (e) => {
      e.stopPropagation();
      refreshDiscovery();
    });
    el.portsMenu.querySelectorAll('[data-pick-url]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        st.portsDropdownOpen = false;
        el.portsMenu.classList.remove('open');
        openUrl(btn.dataset.pickUrl);
      });
    });
    el.portsMenu.querySelectorAll('[data-pick-ext]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        st.portsDropdownOpen = false;
        el.portsMenu.classList.remove('open');
        loadExtensionOnLiveWeb({
          extPath: btn.dataset.pickExt,
          extProject: btn.dataset.pickExtProj || st.project,
          openView: true,
        });
      });
    });
  }

  function renderLauncher() {
    if (st.url) {
      el.launcher.style.display = 'none';
      return;
    }
    el.stage.classList.remove('is-canvas');
    el.launcher.style.display = 'flex';
    el.canvasLayer.style.display = 'none';
    el.canvasTb.style.display = 'none';
    el.frameWrap.style.display = 'none';
    el.cdpShell.style.display = 'none';
    applyCanvasTransform();

    el.launcher.innerHTML = `
      <div class="vsc-bp-launch-card">
        <div class="vsc-bp-launch-head">
          <div class="vsc-bp-launch-icon">${ICONS.globe}</div>
          <div>
            <h3>Visual UI Preview &amp; Comment</h3>
            <p>Mở website, local web app hoặc Chrome Extension ngay trong workspace — bấm <strong>Select &amp; Comment</strong> để chấm trực tiếp vào từng thành phần giao diện và gửi AI sửa.</p>
          </div>
        </div>

        <div class="vsc-bp-launch-section">
          <div class="vsc-bp-launch-label">
            <span>Local Dev Servers đang chạy</span>
            <button type="button" class="vsc-bp-link-btn" data-launch-scan>↻ Quét cổng</button>
          </div>
          ${st.ports.length ? `
            <div class="vsc-bp-launch-grid">
              ${st.ports.map((p) => `
                <button type="button" class="vsc-bp-launch-tile" data-launch-url="${esc(p.url)}">
                  <div class="vsc-bp-launch-tile-top">
                    <span class="vsc-bp-port-dot"></span>
                    <strong>localhost:${esc(p.port)}</strong>
                    ${p.from_project ? '<span class="vsc-bp-tag">project</span>' : ''}
                  </div>
                  <div class="vsc-bp-launch-tile-sub">${esc(p.title)}</div>
                </button>
              `).join('')}
            </div>
          ` : `
            <div class="vsc-bp-launch-empty">
              Chưa thấy dev server local nào đang lắng nghe. Bạn có thể chạy <code>npm run dev</code> ở Terminal bên dưới, hoặc nhập trực tiếp URL (ví dụ <code>http://localhost:3000</code> hay <code>https://...</code>) lên thanh địa chỉ.
            </div>
          `}
        </div>

        ${(st.workspaceExtensions.length || st.extensions.length) ? `
          <div class="vsc-bp-launch-section">
            <div class="vsc-bp-launch-label">
              <span>Chrome Extensions — chạy kèm trang web thật</span>
              <button type="button" class="vsc-bp-link-btn" data-launch-open-ext-mgr>🧩 Quản lý / Load Unpacked</button>
            </div>
            <div class="vsc-bp-launch-grid">
              ${(st.workspaceExtensions.length ? st.workspaceExtensions : st.extensions).slice(0, 6).map((ext) => `
                <button type="button" class="vsc-bp-launch-tile" data-launch-ext="${esc(ext.abs_path || ext.path)}" data-launch-ext-proj="${esc(ext.project || st.project)}">
                  <div class="vsc-bp-launch-tile-top">
                    <span>🧩</span>
                    <strong>${esc(ext.name)}</strong>
                    ${ext.is_built ? '<span class="vsc-bp-tag">built</span>' : ''}
                    ${ext.project && !ext.from_current_project ? `<span class="vsc-bp-tag">${esc(ext.project)}</span>` : ''}
                  </div>
                  <div class="vsc-bp-launch-tile-sub">${esc(ext.path)} · MV${esc(ext.manifest_version)}${ext.side_panel ? ` · Side Panel` : (ext.default_popup ? ` · Popup` : '')}</div>
                </button>
              `).join('')}
            </div>
          </div>
        ` : ''}

        <div class="vsc-bp-launch-tips">
          <span><strong>Fast</strong>: proxy localhost không tốn RAM Chrome, 60fps.</span>
          <span><strong>Chrome</strong>: dùng Chrome thật cho web ngoài, Next.js SPA &amp; Chrome Extension + tự chụp ảnh vùng chọn.</span>
        </div>
      </div>
    `;

    el.launcher.querySelector('[data-launch-scan]')?.addEventListener('click', () => refreshDiscovery());
    el.launcher.querySelectorAll('[data-launch-url]').forEach((b) => {
      b.addEventListener('click', () => openUrl(b.dataset.launchUrl));
    });
    el.launcher.querySelector('[data-launch-open-ext-mgr]')?.addEventListener('click', (e) => {
      e.stopPropagation();
      st.extMenuOpen = true;
      renderExtensionsMenu();
      syncToolbarUi();
    });
    el.launcher.querySelectorAll('[data-launch-ext]').forEach((b) => {
      b.addEventListener('click', () => loadExtensionOnLiveWeb({
        extPath: b.dataset.launchExt,
        extProject: b.dataset.launchExtProj || st.project,
        openView: true,
      }));
    });
  }

  // ── Navigation (Fast Proxy & Real Chrome CDP) ────────────────

  async function openUrl(rawUrl, { forceEngine = null, extensionPath = '' } = {}) {
    const normalized = normalizeTargetUrl(rawUrl);
    if (!normalized) return;
    const myNav = ++navToken;

    const localInfo = parseLocalPortInfo(normalized);
    let nextEngine = forceEngine || st.engine;
    if (extensionPath || normalized.startsWith('chrome-extension://') || !localInfo) {
      nextEngine = 'chrome';
    }

    st.engine = nextEngine;
    st.url = normalized;
    st.popover = null;
    hidePopover();
    savePrefs(st.project, { url: st.url, engine: st.engine, viewportId: st.viewportId });
    el.urlInput.value = st.url;
    el.launcher.style.display = 'none';
    syncToolbarUi();

    if (st.engine === 'fast') {
      detachCdpStream();
      el.cdpShell.style.display = 'none';
      el.frameWrap.style.display = 'flex';
      applyViewportGeometry({ refit: !canvas.initialized });
      setStatus(`Đang cấp vé Preview :${localInfo.port}...`, 'busy');
      try {
        const { data: ticketData } = await bpApi('/api/preview/ticket', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ port: localInfo.port, path: localInfo.pathWithQuery }),
        });
        if (st.disposed || myNav !== navToken) return;
        if (!ticketData?.ok) {
          st.activePreviewOrigin = '';
          setStatus(ticketData?.error || 'Không cấp được vé Preview', 'err');
          window.toast?.(`❌ Preview: ${ticketData?.error || 'blocked'}`, 'var(--red)');
          return;
        }
        if (ticketData.mode === 'isolated_iframe' && ticketData.preview_url && ticketData.preview_origin) {
          st.activePreviewOrigin = ticketData.preview_origin;
          setStatus(`Isolated :${localInfo.port}`, 'ok');
          el.iframe.src = ticketData.preview_url;
          log(`Isolated Preview → ${normalized} (${ticketData.preview_origin})`);
          return;
        }
        // Fallback cleanly to Chrome CDP Stream on remote HTTPS/Tailscale without dedicated preview domain
        st.activePreviewOrigin = '';
        st.engine = 'chrome';
        syncToolbarUi();
        window.toast?.('ℹ️ Host hiện tại chưa có domain Fast Preview — tự chuyển sang Chrome (CDP)', 'var(--yellow)');
        log(`Preview fallback to CDP Stream: ${ticketData.fallback_reason || 'remote host'}`);
      } catch (err) {
        if (st.disposed || myNav !== navToken) return;
        st.activePreviewOrigin = '';
        setStatus(`Lỗi Preview: ${err?.message || err}`, 'err');
        return;
      }
    }

    // Real Chrome (CDP) mode
    st.activePreviewOrigin = '';
    el.frameWrap.style.display = 'none';
    el.cdpShell.style.display = 'block';
    applyViewportGeometry({ refit: !canvas.initialized });
    const vp = getActiveViewport();
    setStatus('Đang mở Chrome...', 'busy');

    try {
      if (!st.cdpRunning || extensionPath) {
        const startPayload = {
          url: normalized,
          width: vp.w,
          height: vp.h,
          project: st.project,
          extension_path: extensionPath || '',
          persistent_profile: st.extPersistentProfile,
          force_takeover: false,
        };
        let resp = await bpApi('/api/preview/cdp/start', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(startPayload),
        });
        if (resp?.status === 409 && resp?.data?.code === 'cdp_session_busy') {
          const activeTask = resp.data?.active_session?.task_label || 'khác';
          const okTakeover = window.confirm(
            `Phiên Chrome Preview đang được sử dụng bởi tác vụ "${activeTask}". Bạn có chắc muốn chuyển quyền phiên Chrome sang đây không?`
          );
          if (!okTakeover) {
            setStatus('Phiên Chrome đang bận', 'err');
            return;
          }
          startPayload.force_takeover = true;
          resp = await bpApi('/api/preview/cdp/start', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(startPayload),
          });
        }
        const { data } = resp;
        if (st.disposed || myNav !== navToken) return;
        if (!data?.ok) {
          setStatus(data?.error || 'Không khởi chạy được Chrome', 'err');
          window.toast?.(`❌ Chrome Preview: ${data?.error || 'failed'}`, 'var(--red)');
          return;
        }
        st.cdpRunning = true;
        syncCdpMetaState(data);
        if (data.extension_warning) {
          window.toast?.(`⚠️ ${data.extension_warning}`, 'var(--yellow)');
        }
        log(`Chrome CDP started (${st.cdpWidth}×${st.cdpHeight}) → ${st.url}`);
      } else {
        const { data } = await bpApi('/api/preview/cdp/navigate', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ url: normalized }),
        });
        if (st.disposed || myNav !== navToken) return;
        if (data?.ok) {
          syncCdpMetaState(data);
        }
      }
      if (st.disposed || myNav !== navToken) return;
      lastSurfaceW = 0;
      lastSurfaceH = 0;
      syncCdpSurfaceScale();
      applyViewportGeometry({ refit: !canvas.userTouched });
      syncToolbarUi();
      setStatus(st.loadedExtensions.length ? `Chrome · ${st.loadedExtensions.length} Ext` : 'Chrome Live', 'ok');
      attachCdpStream();
      setTimeout(syncCdpMetadata, 600);
    } catch (err) {
      if (st.disposed || myNav !== navToken) return;
      setStatus(err.message, 'err');
    }
  }

  async function loadExtensionOnLiveWeb({ extPath, extProject = '', openView = true } = {}) {
    if (!extPath) return;
    const myNav = ++navToken;
    st.selectedExtension = extPath;
    savePrefs(st.project, { selectedExtension: extPath });
    st.extMenuOpen = false;
    el.extMenu.classList.remove('open');

    // Keep the user's real webpage! Never force 400x600 popup-only view.
    let targetUrl = st.url && !st.url.startsWith('chrome-extension://') && st.url !== 'about:blank'
      ? st.url
      : (st.ports[0]?.url || 'https://en.wikipedia.org/wiki/Artificial_intelligence');

    if (st.viewportId === 'extension') {
      st.viewportId = 'responsive';
      savePrefs(st.project, { viewportId: 'responsive' });
    }

    st.engine = 'chrome';
    st.url = targetUrl;
    savePrefs(st.project, { url: st.url, engine: 'chrome', viewportId: st.viewportId });
    el.urlInput.value = st.url;
    el.launcher.style.display = 'none';
    el.frameWrap.style.display = 'none';
    el.cdpShell.style.display = 'block';
    applyViewportGeometry({ refit: !canvas.initialized });
    syncToolbarUi();

    const vp = getActiveViewport();
    const dockH = Math.max(360, Math.round((el.body?.clientHeight || 720) - 34));
    setStatus('Đang nạp Extension...', 'busy');

    try {
      const { data } = await bpApi('/api/preview/cdp/extensions/load', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          project: st.project,
          extension_project: extProject || st.project,
          extension_path: extPath,
          url: targetUrl,
          width: vp.w,
          height: vp.h,
          reload_page: st.extReloadOnLoad,
          open_view: openView,
          view_width: st.extDockWidth,
          view_height: dockH,
          persistent_profile: st.extPersistentProfile,
        }),
      });
      if (st.disposed || myNav !== navToken) return;
      if (!data?.ok) {
        setStatus(data?.error || 'Không nạp được Extension', 'err');
        window.toast?.(`❌ Load Extension: ${data?.error || 'failed'}`, 'var(--red)');
        return;
      }
      st.cdpRunning = true;
      syncCdpMetaState(data);
      lastSurfaceW = 0;
      lastSurfaceH = 0;
      syncCdpSurfaceScale();
      applyViewportGeometry({ refit: !canvas.userTouched });
      syncToolbarUi();
      renderExtensionsMenu();
      setStatus(`Chrome · ${st.loadedExtensions.length} Ext`, 'ok');
      attachCdpStream();
      const loadedName = data.extension?.name || 'Extension';
      window.toast?.(`🧩 Đã nạp "${loadedName}" lên trang web thật${st.extView ? ' (đã mở giao diện cạnh bên)' : ''}`);
      log(`Extension loaded: ${loadedName} (${data.extension?.id || ''}) on ${targetUrl}`);
      setTimeout(syncCdpMetadata, 700);
    } catch (err) {
      if (st.disposed || myNav !== navToken) return;
      setStatus(err.message, 'err');
      window.toast?.(`❌ Load Extension: ${err.message}`, 'var(--red)');
    }
  }

  async function triggerExtensionAction(extId, mode = 'action') {
    if (!st.cdpRunning || !extId) return;
    const dockH = Math.max(360, Math.round((el.body?.clientHeight || 720) - 34));
    const reqW = mode === 'options' ? Math.max(st.extDockWidth, 460) : st.extDockWidth;
    setStatus('Đang mở Extension...', 'busy');
    try {
      const { data } = await bpApi('/api/preview/cdp/extensions/action', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          id: extId,
          mode,
          width: reqW,
          height: dockH,
        }),
      });
      if (!data?.ok) {
        setStatus(data?.error || 'Không kích hoạt được Extension', 'err');
        window.toast?.(`⚠️ ${data?.error || 'Extension action failed'}`, 'var(--yellow)');
        return;
      }
      syncCdpMetaState(data);
      syncToolbarUi();
      renderExtensionsMenu();
      setStatus(`Chrome · ${st.loadedExtensions.length} Ext`, 'ok');
      if (!data.view_opened) {
        window.toast?.('🧩 Đã kích hoạt Action của Extension trực tiếp trên trang web');
      }
    } catch (err) {
      setStatus(err.message, 'err');
    }
  }

  async function closeExtensionView() {
    detachExtViewStream();
    st.extView = null;
    syncExtViewUi();
    renderExtensionsMenu();
    try {
      const { data } = await bpApi('/api/preview/cdp/extensions/view/close', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      });
      if (data?.ok) syncCdpMetaState(data);
    } catch (_) {}
  }

  async function reloadLoadedExtension(extId) {
    if (!st.cdpRunning || !extId) return;
    setStatus('Đang reload Extension...', 'busy');
    try {
      const { data } = await bpApi('/api/preview/cdp/extensions/reload', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: extId, reload_page: st.extReloadOnLoad }),
      });
      if (!data?.ok) {
        setStatus(data?.error || 'Reload extension thất bại', 'err');
        window.toast?.(`❌ Reload Extension: ${data?.error || 'failed'}`, 'var(--red)');
        return;
      }
      syncCdpMetaState(data);
      syncToolbarUi();
      renderExtensionsMenu();
      setStatus(`Chrome · ${st.loadedExtensions.length} Ext`, 'ok');
      window.toast?.('↻ Đã reload mã Extension mới nhất & làm mới trang web');
    } catch (err) {
      setStatus(err.message, 'err');
    }
  }

  async function unloadLoadedExtension(extId) {
    if (!st.cdpRunning || !extId) return;
    try {
      const { data } = await bpApi('/api/preview/cdp/extensions/unload', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: extId, reload_page: st.extReloadOnLoad }),
      });
      if (!data?.ok) {
        window.toast?.(`❌ Gỡ Extension: ${data?.error || 'failed'}`, 'var(--red)');
        return;
      }
      syncCdpMetaState(data);
      syncToolbarUi();
      renderExtensionsMenu();
      setStatus(st.loadedExtensions.length ? `Chrome · ${st.loadedExtensions.length} Ext` : 'Chrome Live', 'ok');
      window.toast?.('🗑️ Đã gỡ Extension khỏi phiên Chrome');
    } catch (err) {
      window.toast?.(`❌ ${err.message}`, 'var(--red)');
    }
  }

  async function stopChromeSession({ silent = false } = {}) {
    detachCdpStream();
    detachExtViewStream();
    if (!st.cdpRunning) return;
    st.cdpRunning = false;
    st.cdpMeta = null;
    st.loadedExtensions = [];
    st.extView = null;
    syncExtViewUi();
    syncToolbarUi();
    renderExtensionsMenu();
    setStatus('Chrome đã dừng', '');
    try {
      await bpApi('/api/preview/cdp/stop', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
      if (!silent) window.toast?.('🛑 Đã dừng phiên Chrome Preview');
    } catch (_) {}
  }

  // ── Chrome CDP Live MJPEG Stream & Lightweight Metadata Sync ──

  function detachCdpStream() {
    streamAttachedSid = '';
    streamRetryCount = 0;
    if (streamRetryTimer) {
      clearTimeout(streamRetryTimer);
      streamRetryTimer = null;
    }
    if (el.streamImg && el.streamImg.getAttribute('src')) {
      el.streamImg.removeAttribute('src');
    }
    if (metaPollTimer) {
      clearInterval(metaPollTimer);
      metaPollTimer = null;
    }
  }

  function attachCdpStream({ force = false, isRetry = false } = {}) {
    if (st.disposed || !st.cdpRunning || st.engine !== 'chrome') return;
    if (!isRetry) {
      streamRetryCount = 0;
      if (streamRetryTimer) {
        clearTimeout(streamRetryTimer);
        streamRetryTimer = null;
      }
    }
    const sid = st.cdpMeta?.session_id || 'active';
    if (!force && streamAttachedSid === sid && el.streamImg.getAttribute('src')) {
      return;
    }
    streamAttachedSid = sid;
    el.streamImg.src = `/api/preview/cdp/stream?sid=${encodeURIComponent(sid)}&_=${Date.now()}`;
    if (!metaPollTimer) {
      metaPollTimer = setInterval(syncCdpMetadata, 3000);
    }
  }

  let metaPollInFlight = false;

  async function syncCdpMetadata() {
    if (st.disposed || !st.cdpRunning || st.engine !== 'chrome') return;
    if (document.hidden || !hostEl.isConnected || metaPollInFlight) return;
    metaPollInFlight = true;
    try {
      const { data } = await bpApi('/api/preview/cdp/status');
      if (st.disposed || !data?.ok) return;
      if (!data.running) {
        st.cdpRunning = false;
        st.loadedExtensions = [];
        st.extView = null;
        detachCdpStream();
        detachExtViewStream();
        syncExtViewUi();
        syncToolbarUi();
        setStatus('Chrome session ended', 'err');
        return;
      }
      const prevExtCount = st.loadedExtensions.length;
      const prevViewId = st.extView?.view_id || '';
      syncCdpMetaState(data);
      if (st.loadedExtensions.length !== prevExtCount || (st.extView?.view_id || '') !== prevViewId) {
        syncToolbarUi();
        if (st.extMenuOpen) renderExtensionsMenu();
      }
      if (data.url && document.activeElement !== el.urlInput && data.url !== st.url) {
        st.url = data.url;
        el.urlInput.value = data.url;
      }
      if (data.title && data.title !== st.displayTitle) {
        st.displayTitle = data.title;
        onTitleChange?.(data.title);
      }
      if (!activeResizeCleanup && data.width && data.height && (data.width !== st.cdpWidth || data.height !== st.cdpHeight)) {
        st.cdpWidth = data.width;
        st.cdpHeight = data.height;
        lastSurfaceW = 0;
        lastSurfaceH = 0;
        syncCdpSurfaceScale();
      }
      if (Array.isArray(data.console_errors) && data.console_errors.length !== st.consoleErrors.length) {
        st.consoleErrors = data.console_errors;
        syncToolbarUi();
        if (st.consoleOpen) renderConsolePopout();
      }
    } catch (_) {} finally {
      metaPollInFlight = false;
    }
  }

  el.streamImg.addEventListener('load', () => {
    streamRetryCount = 0;
    if (streamRetryTimer) {
      clearTimeout(streamRetryTimer);
      streamRetryTimer = null;
    }
  });

  el.streamImg.addEventListener('error', () => {
    if (st.disposed || !st.cdpRunning || st.engine !== 'chrome' || !streamAttachedSid) return;
    if (streamRetryTimer) return;
    if (streamRetryCount >= MAX_STREAM_RETRIES) {
      setStatus('Chrome stream disconnected', 'err');
      return;
    }
    streamRetryCount += 1;
    const delayMs = Math.min(15000, Math.round(800 * Math.pow(1.6, streamRetryCount - 1)));
    streamRetryTimer = setTimeout(async () => {
      streamRetryTimer = null;
      if (st.disposed || !st.cdpRunning || st.engine !== 'chrome') return;
      await syncCdpMetadata();
      if (!st.disposed && st.cdpRunning && st.engine === 'chrome') {
        attachCdpStream({ force: true, isRetry: true });
      }
    }, delayMs);
  });

  async function refreshCdpErrors() {
    try {
      const { data } = await bpApi('/api/preview/cdp/status');
      if (data?.ok && Array.isArray(data.console_errors)) {
        st.consoleErrors = data.console_errors;
        syncToolbarUi();
        if (st.consoleOpen) renderConsolePopout();
      }
    } catch (_) {}
  }

  function clientToCdpCoords(clientX, clientY) {
    const r = el.cdpSurface.getBoundingClientRect();
    const scaleX = (st.cdpWidth || 1280) / Math.max(1, r.width);
    const scaleY = (st.cdpHeight || 800) / Math.max(1, r.height);
    return {
      x: Math.max(0, Math.min(st.cdpWidth, (clientX - r.left) * scaleX)),
      y: Math.max(0, Math.min(st.cdpHeight, (clientY - r.top) * scaleY)),
      scaleX,
      scaleY,
    };
  }

  function cdpToDisplayRect(rect) {
    const ow = el.cdpSurface.offsetWidth || el.cdpSurface.getBoundingClientRect().width || 1;
    const oh = el.cdpSurface.offsetHeight || el.cdpSurface.getBoundingClientRect().height || 1;
    const sx = ow / Math.max(1, st.cdpWidth || 1280);
    const sy = oh / Math.max(1, st.cdpHeight || 800);
    return {
      left: rect.x * sx,
      top: rect.y * sy,
      width: rect.width * sx,
      height: rect.height * sy,
    };
  }

  function hideCdpHover() {
    st.cdpHoverEl = null;
    el.cdpHoverBox.style.display = 'none';
    el.cdpHoverBadge.style.display = 'none';
  }

  function showCdpHover(info, accent = '') {
    if (!info || !info.rect) {
      hideCdpHover();
      return;
    }
    st.cdpHoverEl = info;
    const dr = cdpToDisplayRect(info.rect);
    el.cdpHoverBox.style.display = 'block';
    el.cdpHoverBox.style.left = `${dr.left}px`;
    el.cdpHoverBox.style.top = `${dr.top}px`;
    el.cdpHoverBox.style.width = `${dr.width}px`;
    el.cdpHoverBox.style.height = `${dr.height}px`;
    el.cdpHoverBox.style.borderColor = accent || '#0969da';
    el.cdpHoverBox.style.background = accent ? 'rgba(249,115,22,0.14)' : 'rgba(9,105,218,0.12)';

    const lbl = `${formatElementTagBadge(info)}  ${info.rect.width}×${info.rect.height}`;
    el.cdpHoverBadge.textContent = lbl;
    el.cdpHoverBadge.style.display = 'block';
    el.cdpHoverBadge.style.background = accent || '#0969da';
    const topPos = dr.top >= 26 ? dr.top - 24 : dr.top + dr.height + 4;
    el.cdpHoverBadge.style.left = `${Math.max(4, dr.left)}px`;
    el.cdpHoverBadge.style.top = `${Math.max(4, topPos)}px`;
  }

  async function refreshCdpPinRects() {
    if (!st.cdpRunning || st.engine !== 'chrome' || !st.comments.length) {
      renderCdpPins();
      return;
    }
    try {
      const sels = st.comments.map((c) => c.element?.selector).filter(Boolean);
      const { data } = await bpApi('/api/preview/cdp/pins', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ selectors: sels }),
      });
      if (data?.ok && data.rects) {
        st.cdpPinRects = data.rects;
      }
    } catch (_) {}
    renderCdpPins();
  }

  function renderCdpPins() {
    if (st.engine !== 'chrome') {
      el.cdpPins.innerHTML = '';
      return;
    }
    el.cdpPins.innerHTML = st.comments.map((c, idx) => {
      const rect = st.cdpPinRects[c.element?.selector] || c.element?.rect;
      if (!rect) return '';
      const dr = cdpToDisplayRect(rect);
      const left = Math.max(12, dr.left + dr.width - 2);
      const top = Math.max(12, dr.top + 2);
      return `
        <button
          type="button"
          class="vsc-bp-cdp-pin ${c.id === st.activeCommentId ? 'active' : ''}"
          data-cdp-pin-id="${esc(c.id)}"
          style="left:${left}px;top:${top}px"
          title="#${idx + 1} ${esc(c.comment)}"
        >${idx + 1}</button>
      `;
    }).join('');

    el.cdpPins.querySelectorAll('[data-cdp-pin-id]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        focusComment(btn.dataset.cdpPinId);
      });
    });
  }

  // ── Inline Floating Comment Popover (Antigravity / Codex UX) ──

  function hidePopover() {
    st.popover = null;
    el.popover.style.display = 'none';
    el.popover.innerHTML = '';
    if (st.engine === 'fast') sendToIframe('clear-highlight');
    else if (!st.selectMode) hideCdpHover();
  }

  function openCommentPopover(elementInfo, stageAnchorX, stageAnchorY) {
    if (!elementInfo) return;
    st.popover = {
      element: elementInfo,
      anchorX: stageAnchorX,
      anchorY: stageAnchorY,
      draft: '',
      attachScreenshot: st.engine === 'chrome',
      screenshotDataUrl: '',
      screenshotLoading: st.engine === 'chrome',
    };
    renderPopover();

    // Auto-capture cropped element screenshot in Chrome CDP mode!
    if (st.engine === 'chrome' && st.cdpRunning) {
      bpApi('/api/preview/cdp/screenshot', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ rect: elementInfo.rect || null }),
      }).then(({ data }) => {
        if (!st.popover || st.popover.element !== elementInfo) return;
        st.popover.screenshotLoading = false;
        if (data?.ok && data.data_url) {
          st.popover.screenshotDataUrl = data.data_url;
        }
        updatePopoverScreenshotSlot();
      }).catch(() => {
        if (!st.popover || st.popover.element !== elementInfo) return;
        st.popover.screenshotLoading = false;
        updatePopoverScreenshotSlot();
      });
    }
  }

  function updatePopoverScreenshotSlot() {
    const slot = el.popover.querySelector('[data-pop-shot-slot]');
    if (!slot || !st.popover) return;
    if (st.popover.screenshotLoading) {
      slot.innerHTML = '<span class="vsc-bp-shot-muted">Đang chụp vùng phần tử...</span>';
    } else if (st.popover.screenshotDataUrl) {
      slot.innerHTML = `
        <label class="vsc-bp-shot-row">
          <input type="checkbox" data-pop-shot-chk ${st.popover.attachScreenshot ? 'checked' : ''}>
          <img class="vsc-bp-shot-thumb" src="${st.popover.screenshotDataUrl}" alt="Element preview">
          <span>Đính kèm ảnh vùng chọn vào AI Chat</span>
        </label>
      `;
      slot.querySelector('[data-pop-shot-chk]')?.addEventListener('change', (e) => {
        if (st.popover) st.popover.attachScreenshot = e.target.checked;
      });
    } else {
      slot.innerHTML = '';
    }
  }

  function renderPopover() {
    if (!st.popover) {
      el.popover.style.display = 'none';
      return;
    }
    const { element: info, anchorX, anchorY } = st.popover;
    const comp = info.component;
    const badge = formatElementTagBadge(info);
    const dim = info.rect ? `${info.rect.width}×${info.rect.height}` : '';
    const stSum = formatStylesSummary(info.styles);
    const nextPinNum = st.comments.length + 1;

    el.popover.innerHTML = `
      <div class="vsc-bp-pop-head">
        <div class="vsc-bp-pop-ident">
          <span class="vsc-bp-pop-tag">${esc(badge)}</span>
          ${dim ? `<span class="vsc-bp-pop-dim">${esc(dim)}</span>` : ''}
        </div>
        <button type="button" class="vsc-bp-icon-xs" data-pop-close title="Đóng (Esc)">${ICONS.close}</button>
      </div>
      <div class="vsc-bp-pop-meta">
        <div class="vsc-bp-pop-sel" title="${esc(info.selector)}">${esc(info.selector)}</div>
        ${comp && (comp.name || comp.fileName) ? `
          <button type="button" class="vsc-bp-pop-comp" data-pop-open-src title="Mở file component trong Editor">
            ⚛ ${esc(comp.name || 'Component')}${comp.fileName ? ` · ${esc(comp.fileName.split('/').slice(-2).join('/'))}${comp.lineNumber ? `:${comp.lineNumber}` : ''}` : ''}
          </button>
        ` : ''}
        ${info.text ? `<div class="vsc-bp-pop-text">"${esc(info.text.slice(0, 100))}"</div>` : ''}
        ${stSum ? `<div class="vsc-bp-pop-styles">${esc(stSum)}</div>` : ''}
      </div>
      <textarea class="vsc-bp-pop-ta" data-pop-ta rows="3" placeholder="Nhận xét / yêu cầu sửa giao diện cho phần tử này... (Enter để gửi AI, ⇧Enter xuống dòng)">${esc(st.popover.draft)}</textarea>
      <div class="vsc-bp-pop-shot" data-pop-shot-slot></div>
      <div class="vsc-bp-pop-foot">
        <button type="button" class="vsc-bp-mini-btn" data-pop-pin title="Ghim comment #${nextPinNum} để gom nhiều chỗ rồi gửi 1 lần">${ICONS.pin} Pin #${nextPinNum}</button>
        <div class="vsc-bp-pop-foot-right">
          <button type="button" class="vsc-bp-mini-btn" data-pop-insert title="Chèn vào ô nhập AI Chat (chưa gửi)">Chèn Chat</button>
          <button type="button" class="vsc-bp-mini-btn primary" data-pop-send title="Gửi trực tiếp cho AI xử lý ngay">${ICONS.send} Gửi AI</button>
        </div>
      </div>
    `;

    el.popover.style.display = 'block';
    updatePopoverScreenshotSlot();

    // Clamp popover cleanly inside the preview stage
    const stageRect = el.stage.getBoundingClientRect();
    const popW = 340;
    const popH = el.popover.offsetHeight || 250;
    let left = anchorX + 14;
    if (left + popW > stageRect.width - 12) {
      left = Math.max(12, anchorX - popW - 14);
    }
    let top = anchorY + 14;
    if (top + popH > stageRect.height - 12) {
      top = Math.max(12, stageRect.height - popH - 12);
    }
    el.popover.style.left = `${Math.round(left)}px`;
    el.popover.style.top = `${Math.round(top)}px`;

    const ta = el.popover.querySelector('[data-pop-ta]');
    ta?.focus();
    ta?.addEventListener('input', () => {
      if (st.popover) st.popover.draft = ta.value;
    });
    ta?.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        hidePopover();
      } else if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        submitPopover({ mode: 'send' });
      } else if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
        e.preventDefault();
        submitPopover({ mode: 'pin' });
      }
    });

    el.popover.querySelector('[data-pop-close]')?.addEventListener('click', () => hidePopover());
    el.popover.querySelector('[data-pop-pin]')?.addEventListener('click', () => submitPopover({ mode: 'pin' }));
    el.popover.querySelector('[data-pop-insert]')?.addEventListener('click', () => submitPopover({ mode: 'insert' }));
    el.popover.querySelector('[data-pop-send]')?.addEventListener('click', () => submitPopover({ mode: 'send' }));
    el.popover.querySelector('[data-pop-open-src]')?.addEventListener('click', () => {
      if (comp?.fileName && typeof onOpenFile === 'function') {
        onOpenFile(comp.fileName, comp.lineNumber || 1);
      }
    });
  }

  function submitPopover({ mode = 'pin' } = {}) {
    if (!st.popover) return;
    const text = (st.popover.draft || el.popover.querySelector('[data-pop-ta]')?.value || '').trim();
    if (!text) {
      window.toast?.('⚠️ Nhập nhận xét trước khi ghim hoặc gửi AI', 'var(--yellow)');
      el.popover.querySelector('[data-pop-ta]')?.focus();
      return;
    }

    const commentObj = {
      id: `cm_${st.nextCommentSeq++}`,
      comment: text,
      element: st.popover.element,
      screenshotDataUrl: (st.popover.attachScreenshot && st.popover.screenshotDataUrl) ? st.popover.screenshotDataUrl : '',
      createdAt: Date.now(),
    };

    if (mode === 'pin') {
      st.comments.push(commentObj);
      st.activeCommentId = commentObj.id;
      st.drawerOpen = true;
      hidePopover();
      syncToolbarUi();
      renderCommentsDrawer();
      if (st.engine === 'fast') syncIframePins();
      else renderCdpPins();
      window.toast?.(`📌 Đã ghim comment #${st.comments.length} — tiếp tục chọn hoặc bấm "Send All"`);
      return;
    }

    const vp = getActiveViewport();
    const md = formatCommentsMarkdown([commentObj], { url: st.url, viewport: `${vp.w}×${vp.h}` });
    const atts = commentObj.screenshotDataUrl
      ? [{ filename: `element_${commentObj.element.tag || 'ui'}.png`, dataUrl: commentObj.screenshotDataUrl }]
      : [];

    hidePopover();
    setSelectMode(false);
    if (mode === 'insert') {
      onInsertToChat?.(md, atts);
    } else {
      onSendToChat?.(md, atts);
    }
  }

  // ── Comments Review Drawer ───────────────────────────────────

  function focusComment(commentId) {
    st.activeCommentId = commentId;
    st.drawerOpen = true;
    const cm = st.comments.find((c) => c.id === commentId);
    renderCommentsDrawer();
    syncToolbarUi();
    if (!cm) return;
    if (st.engine === 'fast') {
      syncIframePins();
      if (cm.element?.selector) {
        sendToIframe('highlight-selector', { selector: cm.element.selector, scroll: true });
      }
    } else {
      renderCdpPins();
      showCdpHover(cm.element, '#f97316');
    }
  }

  function sendAllComments({ sendNow = true } = {}) {
    if (!st.comments.length) return;
    const vp = getActiveViewport();
    const md = formatCommentsMarkdown(st.comments, { url: st.url, viewport: `${vp.w}×${vp.h}` });
    const atts = st.comments
      .filter((c) => c.screenshotDataUrl)
      .slice(0, 4)
      .map((c, idx) => ({ filename: `comment_${idx + 1}_${c.element?.tag || 'ui'}.png`, dataUrl: c.screenshotDataUrl }));

    setSelectMode(false);
    if (sendNow) {
      onSendToChat?.(md, atts);
      st.comments = [];
      st.activeCommentId = '';
      st.drawerOpen = false;
      renderCommentsDrawer();
      syncToolbarUi();
      if (st.engine === 'fast') syncIframePins();
      else renderCdpPins();
    } else {
      onInsertToChat?.(md, atts);
    }
  }

  function renderCommentsDrawer() {
    if (!st.drawerOpen) {
      el.drawer.style.display = 'none';
      return;
    }
    el.drawer.style.display = 'flex';
    el.drawer.innerHTML = `
      <div class="vsc-bp-drawer-head">
        <span class="vsc-bp-drawer-title">${ICONS.comment} Pinned UI Comments (${st.comments.length})</span>
        <div class="vsc-bp-drawer-acts">
          ${st.comments.length ? `
            <button type="button" class="vsc-bp-mini-btn" data-drw-clear title="Xóa tất cả">${ICONS.trash} Clear</button>
            <button type="button" class="vsc-bp-mini-btn" data-drw-insert title="Chèn toàn bộ vào khung chat">Chèn Chat</button>
            <button type="button" class="vsc-bp-mini-btn primary" data-drw-send-all title="Gửi toàn bộ cho AI ngay">${ICONS.send} Gửi tất cả (${st.comments.length})</button>
          ` : ''}
          <button type="button" class="vsc-bp-icon-xs" data-drw-close title="Thu gọn">${ICONS.close}</button>
        </div>
      </div>
      <div class="vsc-bp-drawer-list">
        ${st.comments.length ? st.comments.map((c, idx) => `
          <div class="vsc-bp-cm-item ${c.id === st.activeCommentId ? 'active' : ''}" data-cm-focus="${esc(c.id)}">
            <span class="vsc-bp-cm-num">${idx + 1}</span>
            <div class="vsc-bp-cm-body">
              <div class="vsc-bp-cm-top">
                <span class="vsc-bp-pop-tag">${esc(formatElementTagBadge(c.element))}</span>
                <span class="vsc-bp-cm-sel">${esc(c.element?.selector || '')}</span>
                ${c.element?.component?.fileName ? `<button type="button" class="vsc-bp-cm-src" data-cm-src="${esc(c.element.component.fileName)}" data-cm-line="${esc(c.element.component.lineNumber || 1)}">⚛ ${esc(c.element.component.name || c.element.component.fileName.split('/').pop())}</button>` : ''}
              </div>
              <div class="vsc-bp-cm-msg">${esc(c.comment)}</div>
            </div>
            ${c.screenshotDataUrl ? `<img class="vsc-bp-cm-thumb" src="${c.screenshotDataUrl}" alt="">` : ''}
            <button type="button" class="vsc-bp-icon-xs" data-cm-del="${esc(c.id)}" title="Xóa comment này">${ICONS.close}</button>
          </div>
        `).join('') : '<div class="vsc-bp-drawer-empty">Chưa có comment nào. Bật <strong>Select &amp; Comment</strong> rồi bấm vào thành phần trên trang để ghi chú.</div>'}
      </div>
    `;

    el.drawer.querySelector('[data-drw-close]')?.addEventListener('click', () => {
      st.drawerOpen = false;
      renderCommentsDrawer();
      syncToolbarUi();
    });
    el.drawer.querySelector('[data-drw-clear]')?.addEventListener('click', () => {
      st.comments = [];
      st.activeCommentId = '';
      renderCommentsDrawer();
      syncToolbarUi();
      if (st.engine === 'fast') syncIframePins();
      else renderCdpPins();
    });
    el.drawer.querySelector('[data-drw-insert]')?.addEventListener('click', () => sendAllComments({ sendNow: false }));
    el.drawer.querySelector('[data-drw-send-all]')?.addEventListener('click', () => sendAllComments({ sendNow: true }));

    el.drawer.querySelectorAll('[data-cm-focus]').forEach((row) => {
      row.addEventListener('click', (e) => {
        if (e.target.closest('[data-cm-del]') || e.target.closest('[data-cm-src]')) return;
        focusComment(row.dataset.cmFocus);
      });
    });
    el.drawer.querySelectorAll('[data-cm-src]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        onOpenFile?.(btn.dataset.cmSrc, Number(btn.dataset.cmLine || 1));
      });
    });
    el.drawer.querySelectorAll('[data-cm-del]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const id = btn.dataset.cmDel;
        st.comments = st.comments.filter((c) => c.id !== id);
        if (st.activeCommentId === id) st.activeCommentId = '';
        renderCommentsDrawer();
        syncToolbarUi();
        if (st.engine === 'fast') syncIframePins();
        else renderCdpPins();
      });
    });
  }

  // ── Console Errors Popout ────────────────────────────────────

  function renderConsolePopout() {
    if (!st.consoleOpen) {
      el.consolePop.style.display = 'none';
      return;
    }
    el.consolePop.style.display = 'flex';
    el.consolePop.innerHTML = `
      <div class="vsc-bp-drawer-head">
        <span class="vsc-bp-drawer-title">⊗ Console Errors (${st.consoleErrors.length})</span>
        <div class="vsc-bp-drawer-acts">
          ${st.consoleErrors.length ? '<button type="button" class="vsc-bp-mini-btn" data-con-clear>Clear</button>' : ''}
          <button type="button" class="vsc-bp-icon-xs" data-con-close>${ICONS.close}</button>
        </div>
      </div>
      <div class="vsc-bp-console-list">
        ${st.consoleErrors.length ? st.consoleErrors.slice().reverse().map((err, i) => `
          <div class="vsc-bp-con-row">
            <div class="vsc-bp-con-msg">${esc(err.message)}</div>
            <div class="vsc-bp-con-foot">
              <span class="vsc-bp-con-url">${esc(err.url || '')}</span>
              <button type="button" class="vsc-bp-mini-btn" data-con-ask="${i}">Ask AI</button>
            </div>
          </div>
        `).join('') : '<div class="vsc-bp-drawer-empty">Không có lỗi console nào được ghi nhận.</div>'}
      </div>
    `;

    el.consolePop.querySelector('[data-con-close]')?.addEventListener('click', () => {
      st.consoleOpen = false;
      renderConsolePopout();
      syncToolbarUi();
    });
    el.consolePop.querySelector('[data-con-clear]')?.addEventListener('click', () => {
      st.consoleErrors = [];
      renderConsolePopout();
      syncToolbarUi();
    });
    const rev = st.consoleErrors.slice().reverse();
    el.consolePop.querySelectorAll('[data-con-ask]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const err = rev[Number(btn.dataset.conAsk)];
        if (!err) return;
        const prompt = `### ⊗ Browser Console Error\n- **URL**: \`${err.url || st.url}\`\n- **Error**:\n\`\`\`\n${err.message}\n\`\`\`\nHãy tìm nguyên nhân và đề xuất cách sửa.`;
        onSendToChat?.(prompt, []);
        st.consoleOpen = false;
        renderConsolePopout();
        syncToolbarUi();
      });
    });
  }

  // ── Global Iframe Message Bridge ─────────────────────────────

  const _ALLOWED_INBOUND_MSG_TYPES = new Set([
    'ready',
    'mode-changed',
    'element-picked',
    'pin-clicked',
    'console-error',
  ]);
  const onWindowMessage = (e) => {
    if (st.disposed || !st.activePreviewOrigin || e.origin !== st.activePreviewOrigin) return;
    const msg = e.data;
    if (!msg || typeof msg !== 'object' || msg.source !== 'sf-preview-inspector') return;
    if (!_ALLOWED_INBOUND_MSG_TYPES.has(msg.type)) return;
    if (!el.iframe || e.source !== el.iframe.contentWindow) return;

    if (msg.type === 'ready') {
      if (msg.payload?.url && document.activeElement !== el.urlInput) {
        st.url = msg.payload.url;
        el.urlInput.value = st.url;
      }
      if (msg.payload?.title) {
        st.displayTitle = msg.payload.title;
        onTitleChange?.(msg.payload.title);
      }
      sendToIframe('set-mode', { selectMode: st.selectMode });
      syncIframePins();
    } else if (msg.type === 'mode-changed') {
      st.selectMode = Boolean(msg.payload?.selectMode);
      syncToolbarUi();
    } else if (msg.type === 'element-picked') {
      const info = msg.payload?.element;
      if (!info) return;
      const iframeRect = el.iframe.getBoundingClientRect();
      const stageRect = el.stage.getBoundingClientRect();
      const sc = isCanvasActive() ? (canvas.scale || 1) : 1;
      const ax = (iframeRect.left - stageRect.left) + Number(msg.payload.clientX || (info.rect?.x || 100)) * sc;
      const ay = (iframeRect.top - stageRect.top) + Number(msg.payload.clientY || (info.rect?.y || 100)) * sc;
      openCommentPopover(info, ax, ay);
    } else if (msg.type === 'pin-clicked') {
      if (msg.payload?.id) focusComment(msg.payload.id);
    } else if (msg.type === 'console-error') {
      if (msg.payload?.message) {
        st.consoleErrors.push(msg.payload);
        if (st.consoleErrors.length > 50) st.consoleErrors.shift();
        syncToolbarUi();
        if (st.consoleOpen) renderConsolePopout();
      }
    }
  };
  window.addEventListener('message', onWindowMessage);

  // ── Toolbar & Canvas Event Bindings ──────────────────────────

  el.urlInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      st.portsDropdownOpen = false;
      el.portsMenu.classList.remove('open');
      openUrl(el.urlInput.value);
    } else if (e.key === 'Escape') {
      st.portsDropdownOpen = false;
      el.portsMenu.classList.remove('open');
    }
  });

  el.portsToggle.addEventListener('click', (e) => {
    e.stopPropagation();
    st.portsDropdownOpen = !st.portsDropdownOpen;
    if (st.portsDropdownOpen) {
      st.extMenuOpen = false;
      el.extMenu.classList.remove('open');
      refreshDiscovery();
    }
    el.portsMenu.classList.toggle('open', st.portsDropdownOpen);
  });

  el.extToggle.addEventListener('click', (e) => {
    e.stopPropagation();
    st.extMenuOpen = !st.extMenuOpen;
    if (st.extMenuOpen) {
      st.portsDropdownOpen = false;
      el.portsMenu.classList.remove('open');
      renderExtensionsMenu();
      refreshDiscovery();
    } else {
      el.extMenu.classList.remove('open');
    }
    syncToolbarUi();
  });

  el.extMenu.addEventListener('click', (e) => e.stopPropagation());

  const onDocClick = (e) => {
    if (st.portsDropdownOpen && !hostEl.querySelector('.vsc-bp-url-wrap')?.contains(e.target)) {
      st.portsDropdownOpen = false;
      el.portsMenu.classList.remove('open');
    }
    if (st.extMenuOpen && !el.extBar?.contains(e.target)) {
      st.extMenuOpen = false;
      el.extMenu.classList.remove('open');
      syncToolbarUi();
    }
  };
  document.addEventListener('click', onDocClick);

  hostEl.querySelector('[data-bp-back]')?.addEventListener('click', async () => {
    if (st.engine === 'fast') {
      try { el.iframe.contentWindow?.history.back(); } catch (_) {}
    } else if (st.cdpRunning) {
      await bpApi('/api/preview/cdp/navigate', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ action: 'back' }) });
      setTimeout(syncCdpMetadata, 450);
    }
  });
  hostEl.querySelector('[data-bp-fwd]')?.addEventListener('click', async () => {
    if (st.engine === 'fast') {
      try { el.iframe.contentWindow?.history.forward(); } catch (_) {}
    } else if (st.cdpRunning) {
      await bpApi('/api/preview/cdp/navigate', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ action: 'forward' }) });
      setTimeout(syncCdpMetadata, 450);
    }
  });
  hostEl.querySelector('[data-bp-reload]')?.addEventListener('click', async () => {
    if (!st.url) { refreshDiscovery(); return; }
    if (st.engine === 'fast') {
      try { el.iframe.contentWindow?.location.reload(); } catch (_) { openUrl(st.url); }
    } else if (st.cdpRunning) {
      await bpApi('/api/preview/cdp/navigate', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ action: 'reload' }) });
      setTimeout(syncCdpMetadata, 600);
    } else {
      openUrl(st.url);
    }
  });

  hostEl.querySelectorAll('[data-bp-engine]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const next = btn.dataset.bpEngine;
      if (!next || next === st.engine) return;
      if (next === 'fast' && st.url && !parseLocalPortInfo(st.url)) {
        window.toast?.('ℹ️ Fast mode chỉ áp dụng cho localhost — dùng Chrome cho URL bên ngoài hoặc Extension', 'var(--yellow)');
        return;
      }
      st.engine = next;
      savePrefs(st.project, { engine: st.engine });
      syncToolbarUi();
      if (st.url) openUrl(st.url, { forceEngine: next });
    });
  });

  el.selectBtn.addEventListener('click', () => {
    if (!st.url) {
      window.toast?.('⚠️ Hãy mở một trang web hoặc dev server trước', 'var(--yellow)');
      return;
    }
    setSelectMode(!st.selectMode);
  });

  hostEl.querySelectorAll('[data-bp-vp]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      st.viewportId = btn.dataset.bpVp;
      savePrefs(st.project, { viewportId: st.viewportId });
      syncToolbarUi();
      applyViewportGeometry({ refit: true });
      if (st.engine === 'chrome' && st.cdpRunning) {
        const vp = getActiveViewport();
        await applyCdpViewport(vp.w, vp.h);
        if (isCanvasActive()) fitCanvasView();
      }
    });
  });

  // Direct W × H numeric inputs in subbar
  const commitDimInputs = () => {
    const vp = getActiveViewport();
    const w = clampVpW(el.dimW.value || vp.w);
    const h = clampVpH(el.dimH.value || vp.h);
    setCustomViewport(w, h);
  };
  [el.dimW, el.dimH].forEach((inp) => {
    inp?.addEventListener('change', commitDimInputs);
    inp?.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        commitDimInputs();
        inp.blur();
      } else if (e.key === 'Escape') {
        syncDimInputs();
        inp.blur();
      }
    });
  });

  // Floating Canvas Zoom Toolbar buttons
  el.zoomOutBtn?.addEventListener('click', () => canvasZoomBy(1 / 1.22));
  el.zoomInBtn?.addEventListener('click', () => canvasZoomBy(1.22));
  el.zoomResetBtn?.addEventListener('click', () => resetCanvasZoom());
  el.zoomFitBtn?.addEventListener('click', () => fitCanvasView());

  // Canvas Pan (click & drag outside frame, middle-mouse anywhere, or Space + drag anywhere)
  const isCanvasUiTarget = (t) => Boolean(
    t.closest('.vsc-bp-canvas-tb, .vsc-bp-popover, .vsc-bp-console-pop, .vsc-bp-rh, .vsc-bp-launcher')
  );
  const isInsidePreviewTarget = (t) => Boolean(
    t.closest('.vsc-bp-frame-wrap, .vsc-bp-cdp-shell')
  );

  function startCanvasPan(e) {
    if (!isCanvasActive()) return;
    if (activePanCleanup) activePanCleanup();
    const startX = e.clientX;
    const startY = e.clientY;
    const startTx = canvas.tx;
    const startTy = canvas.ty;
    let moved = false;

    const onMove = (ev) => {
      const dx = ev.clientX - startX;
      const dy = ev.clientY - startY;
      if (!moved && Math.hypot(dx, dy) > 3) {
        moved = true;
        el.stage.classList.add('is-panning');
        document.body.style.userSelect = 'none';
      }
      if (moved) {
        canvas.tx = startTx + dx;
        canvas.ty = startTy + dy;
        canvas.initialized = true;
        canvas.userTouched = true;
        applyCanvasTransform();
      }
    };

    const finish = () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', finish);
      window.removeEventListener('pointercancel', finish);
      activePanCleanup = null;
      el.stage.classList.remove('is-panning');
      document.body.style.userSelect = '';
    };

    activePanCleanup = finish;
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', finish);
    window.addEventListener('pointercancel', finish);
  }

  el.stage.addEventListener('pointerdown', (e) => {
    if (!isCanvasActive() || isCanvasUiTarget(e.target)) return;
    const isMiddle = e.button === 1;
    const isOutsideLeft = e.button === 0 && !isInsidePreviewTarget(e.target);
    const isSpaceLeft = e.button === 0 && spacePanActive;
    if (!isMiddle && !isOutsideLeft && !isSpaceLeft) return;
    e.preventDefault();
    startCanvasPan(e);
  });

  // Double-click dotted background to Fit & Center (just like Feature Map)
  el.stage.addEventListener('dblclick', (e) => {
    if (!isCanvasActive() || isCanvasUiTarget(e.target) || isInsidePreviewTarget(e.target)) return;
    e.preventDefault();
    fitCanvasView();
  });

  // Smooth Wheel / Pinch Zoom on dotted canvas (matches Feature Map feel)
  function handleCanvasWheelZoom(e, overrideCx = null, overrideCy = null) {
    if (!isCanvasActive()) return;
    e.preventDefault();
    const rect = el.stage.getBoundingClientRect();
    const cx = overrideCx != null ? overrideCx : (e.clientX - rect.left);
    const cy = overrideCy != null ? overrideCy : (e.clientY - rect.top);
    const clampedDelta = Math.max(-60, Math.min(60, e.deltaY));
    const factor = Math.exp(-clampedDelta * (e.ctrlKey || e.metaKey ? 0.01 : 0.0028));
    canvasZoomAt((canvas.scale || 1) * factor, cx, cy);
  }

  el.stage.addEventListener('wheel', (e) => {
    if (!isCanvasActive() || isCanvasUiTarget(e.target)) return;
    const insidePreview = isInsidePreviewTarget(e.target);
    if (insidePreview && !(e.ctrlKey || e.metaKey)) return;
    handleCanvasWheelZoom(e);
  }, { passive: false });

  // Same-origin iframe bridge: Mac trackpad pinch-zoom (Ctrl+Wheel) & Space-pan right over Fast iframe!
  function bindIframeCanvasBridge() {
    try {
      const iw = el.iframe?.contentWindow;
      if (!iw || iw.__sfCanvasBridgeBound) return;
      iw.__sfCanvasBridgeBound = true;
      iw.addEventListener('wheel', (ev) => {
        if (!isCanvasActive() || !(ev.ctrlKey || ev.metaKey)) return;
        ev.preventDefault();
        const ir = el.iframe.getBoundingClientRect();
        const sr = el.stage.getBoundingClientRect();
        const sc = canvas.scale || 1;
        const cx = (ir.left - sr.left) + ev.clientX * sc;
        const cy = (ir.top - sr.top) + ev.clientY * sc;
        const clampedDelta = Math.max(-60, Math.min(60, ev.deltaY));
        const factor = Math.exp(-clampedDelta * 0.01);
        canvasZoomAt(sc * factor, cx, cy);
      }, { passive: false });
      iw.addEventListener('keydown', (ev) => {
        if (ev.code === 'Space' && !ev.repeat && isCanvasActive()) {
          const tag = (ev.target?.tagName || '').toLowerCase();
          if (tag === 'input' || tag === 'textarea' || tag === 'select' || ev.target?.isContentEditable) return;
          ev.preventDefault();
          setSpacePan(true);
        }
      });
      iw.addEventListener('keyup', (ev) => {
        if (ev.code === 'Space') setSpacePan(false);
      });
    } catch (_) {}
  }
  el.iframe.addEventListener('load', bindIframeCanvasBridge);

  // Interactive Edge & Corner Drag-Resize Handles (1:1 at any Zoom & Pan!)
  function startViewportDrag(e, dir, target) {
    if (e.button !== 0) return;
    e.preventDefault();
    e.stopPropagation();
    if (activeResizeCleanup) activeResizeCleanup();

    const vp = getActiveViewport();
    const isCdp = target === 'cdp';
    const handleEl = e.currentTarget;

    const startW = isCdp ? (st.cdpWidth || vp.w) : vp.w;
    const startH = isCdp ? (st.cdpHeight || vp.h) : vp.h;
    const startX = e.clientX;
    const startY = e.clientY;
    const startTx = canvas.tx;
    const scale = isCanvasActive() ? Math.max(0.25, canvas.scale || 1) : 1;

    let curW = startW;
    let curH = startH;
    let moved = false;

    const cursorMap = { w: 'ew-resize', e: 'ew-resize', s: 'ns-resize', se: 'nwse-resize' };
    el.stage.classList.add('is-resizing');
    handleEl.classList.add('is-dragging');
    document.body.style.cursor = cursorMap[dir] || '';
    document.body.style.userSelect = 'none';

    const showHud = (w, h) => {
      el.resizeHud.textContent = `${w} × ${h} px`;
      el.resizeHud.style.display = 'block';
    };
    showHud(curW, curH);

    try {
      handleEl.setPointerCapture?.(e.pointerId);
    } catch (_) {}

    const onMove = (ev) => {
      moved = true;
      const dx = (ev.clientX - startX) / scale;
      const dy = (ev.clientY - startY) / scale;
      let nextW = startW;
      let nextH = startH;

      if (dir === 'e' || dir === 'se') {
        nextW = clampVpW(startW + dx);
      } else if (dir === 'w') {
        nextW = clampVpW(startW - dx);
      }

      if (dir === 's' || dir === 'se') {
        nextH = clampVpH(startH + dy);
      }

      if (nextW === curW && nextH === curH) return;
      curW = nextW;
      curH = nextH;

      st.viewportId = 'custom';
      st.customW = curW;
      st.customH = curH;

      // Pin right edge rock-solid when dragging left handle
      if (dir === 'w' && isCanvasActive()) {
        canvas.tx = startTx - (curW - startW) * scale;
        canvas.userTouched = true;
        applyCanvasTransform();
      }

      if (!isCdp) {
        el.frameWrap.classList.remove('is-fit');
        el.frameWrap.style.width = `${curW}px`;
        el.frameWrap.style.height = `${curH}px`;
      } else {
        el.cdpSurface.style.width = `${curW}px`;
        el.cdpSurface.style.height = `${curH}px`;
        el.streamImg.style.width = `${curW}px`;
        el.streamImg.style.height = `${curH}px`;
      }

      syncDimInputs(curW, curH);
      showHud(curW, curH);
    };

    const finish = () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', finish);
      window.removeEventListener('pointercancel', finish);
      activeResizeCleanup = null;
      el.stage.classList.remove('is-resizing');
      handleEl.classList.remove('is-dragging');
      document.body.style.cursor = '';
      document.body.style.userSelect = '';
      el.resizeHud.style.display = 'none';
      try {
        handleEl.releasePointerCapture?.(e.pointerId);
      } catch (_) {}

      if (moved) {
        savePrefs(st.project, { viewportId: 'custom', customW: curW, customH: curH });
        syncToolbarUi();
        if (isCdp && st.cdpRunning) {
          applyCdpViewport(curW, curH);
        } else {
          syncDimInputs(curW, curH);
        }
      }
    };

    activeResizeCleanup = () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', finish);
      window.removeEventListener('pointercancel', finish);
      el.stage.classList.remove('is-resizing');
      handleEl.classList.remove('is-dragging');
      document.body.style.cursor = '';
      document.body.style.userSelect = '';
      el.resizeHud.style.display = 'none';
      activeResizeCleanup = null;
    };

    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', finish);
    window.addEventListener('pointercancel', finish);
  }

  hostEl.querySelectorAll('[data-bp-rh]').forEach((rh) => {
    const dir = rh.dataset.bpRh;
    const target = rh.dataset.bpRhTarget || 'fast';
    rh.addEventListener('pointerdown', (e) => startViewportDrag(e, dir, target));
    rh.addEventListener('dblclick', (e) => {
      e.preventDefault();
      e.stopPropagation();
      const hr = el.stage.getBoundingClientRect();
      const vp = getActiveViewport();
      if (dir === 'se') {
        st.viewportId = 'responsive';
        savePrefs(st.project, { viewportId: 'responsive' });
        syncToolbarUi();
        applyViewportGeometry();
        if (st.engine === 'chrome' && st.cdpRunning) {
          const fitVp = getActiveViewport();
          applyCdpViewport(fitVp.w, fitVp.h);
        }
      } else if (dir === 'w' || dir === 'e') {
        setCustomViewport(Math.round((hr.width || 900) - 72), vp.h, { refit: true });
      } else if (dir === 's') {
        setCustomViewport(vp.w, Math.round((hr.height || 700) - 72), { refit: true });
      }
    });
  });

  // Docked Extension View controls (Reload, Open Full Tab, Close, Resize Sash, Live Input)
  el.extDockReload?.addEventListener('click', async () => {
    try {
      await bpApi('/api/preview/cdp/extensions/view/reload', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      });
    } catch (_) {}
  });
  el.extDockTab?.addEventListener('click', async () => {
    const extUrl = st.extView?.url;
    if (!extUrl) return;
    await closeExtensionView();
    openUrl(extUrl, { forceEngine: 'chrome' });
  });
  el.extDockClose?.addEventListener('click', () => closeExtensionView());

  el.extDockSash?.addEventListener('pointerdown', (e) => {
    if (e.button !== 0 || !st.extView) return;
    e.preventDefault();
    e.stopPropagation();
    if (activeSashCleanup) activeSashCleanup();
    const startX = e.clientX;
    const startW = st.extDockWidth;
    let curW = startW;
    document.body.style.cursor = 'ew-resize';
    document.body.style.userSelect = 'none';
    el.extDock.classList.add('is-resizing');

    const onMove = (ev) => {
      curW = Math.max(280, Math.min(720, Math.round(startW - (ev.clientX - startX))));
      st.extDockWidth = curW;
      el.extDock.style.width = `${curW}px`;
    };
    const cleanupSash = () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      window.removeEventListener('pointercancel', onUp);
      document.body.style.cursor = '';
      document.body.style.userSelect = '';
      el.extDock?.classList.remove('is-resizing');
      activeSashCleanup = null;
    };
    const onUp = async () => {
      cleanupSash();
      if (st.disposed) return;
      savePrefs(st.project, { extDockWidth: curW });
      applyViewportGeometry();
      if (st.extView) {
        const dockH = Math.max(320, Math.round(el.extDockBody?.clientHeight || 720));
        try {
          const { data } = await bpApi('/api/preview/cdp/extensions/view/viewport', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ width: curW, height: dockH }),
          });
          if (!st.disposed && data?.ok && data.ext_view) {
            st.extView = data.ext_view;
          }
        } catch (_) {}
      }
    };
    activeSashCleanup = cleanupSash;
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    window.addEventListener('pointercancel', onUp);
  });

  function getEventModifiers(e) {
    return (e.altKey ? 1 : 0) | (e.ctrlKey ? 2 : 0) | (e.metaKey ? 4 : 0) | (e.shiftKey ? 8 : 0);
  }

  function mapMouseButton(btn) {
    return btn === 2 ? 'right' : (btn === 1 ? 'middle' : 'left');
  }

  function clientToExtViewCoords(clientX, clientY) {
    const r = el.extDockSurface.getBoundingClientRect();
    const natW = st.extView?.width || st.extDockWidth || 380;
    const natH = st.extView?.height || 720;
    const sx = natW / Math.max(1, r.width);
    const sy = natH / Math.max(1, r.height);
    return {
      x: Math.max(0, Math.min(natW, (clientX - r.left) * sx)),
      y: Math.max(0, Math.min(natH, (clientY - r.top) * sy)),
    };
  }

  // Interactive Pointer, Drag-Select, Wheel & Keyboard for Docked Extension View
  let extMouseDown = false;
  let extDownBtn = 'left';
  let extMoveLastTs = 0;
  el.extOverlay?.addEventListener('mousedown', (e) => {
    if (!st.extView || !st.cdpRunning) return;
    e.preventDefault();
    el.extOverlay.focus();
    extMouseDown = true;
    extDownBtn = mapMouseButton(e.button);
    const pt = clientToExtViewCoords(e.clientX, e.clientY);
    bpApi('/api/preview/cdp/extensions/view/input', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        kind: 'mousedown', x: pt.x, y: pt.y, button: extDownBtn,
        buttons: e.buttons || 1, clickCount: e.detail || 1, modifiers: getEventModifiers(e),
      }),
    }).catch(() => {});

    const onExtUp = (ev) => {
      window.removeEventListener('mouseup', onExtUp);
      if (!extMouseDown) return;
      extMouseDown = false;
      const upPt = clientToExtViewCoords(ev.clientX, ev.clientY);
      bpApi('/api/preview/cdp/extensions/view/input', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          kind: 'mouseup', x: upPt.x, y: upPt.y, button: extDownBtn,
          clickCount: ev.detail || 1, modifiers: getEventModifiers(ev),
        }),
      }).catch(() => {});
    };
    window.addEventListener('mouseup', onExtUp);
  });

  el.extOverlay?.addEventListener('mousemove', (e) => {
    if (!st.extView || !st.cdpRunning) return;
    const now = performance.now();
    const minGap = extMouseDown ? 24 : 75;
    if (now - extMoveLastTs < minGap) return;
    extMoveLastTs = now;
    const pt = clientToExtViewCoords(e.clientX, e.clientY);
    bpApi('/api/preview/cdp/extensions/view/input', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        kind: 'mousemove', x: pt.x, y: pt.y,
        buttons: extMouseDown ? (e.buttons || 1) : 0,
        modifiers: getEventModifiers(e),
      }),
    }).catch(() => {});
  });

  el.extOverlay?.addEventListener('contextmenu', (e) => {
    if (st.extView && st.cdpRunning) e.preventDefault();
  });

  let extWheelAccum = { dx: 0, dy: 0, x: 0, y: 0, has: false };
  let extWheelTimer = null;
  let extWheelInFlight = false;
  function flushExtWheelBatch() {
    extWheelTimer = null;
    if (extWheelInFlight || !extWheelAccum.has || !st.extView || st.disposed) return;
    const payload = { kind: 'wheel', x: extWheelAccum.x, y: extWheelAccum.y, deltaX: extWheelAccum.dx, deltaY: extWheelAccum.dy };
    extWheelAccum.dx = 0;
    extWheelAccum.dy = 0;
    extWheelAccum.has = false;
    extWheelInFlight = true;
    bpApi('/api/preview/cdp/extensions/view/input', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }).catch(() => {}).finally(() => {
      extWheelInFlight = false;
      if (extWheelAccum.has && !st.disposed) flushExtWheelBatch();
    });
  }
  el.extOverlay?.addEventListener('wheel', (e) => {
    if (!st.extView || !st.cdpRunning) return;
    e.preventDefault();
    const pt = clientToExtViewCoords(e.clientX, e.clientY);
    extWheelAccum.dx += e.deltaX;
    extWheelAccum.dy += e.deltaY;
    extWheelAccum.x = pt.x;
    extWheelAccum.y = pt.y;
    extWheelAccum.has = true;
    if (!extWheelTimer && !extWheelInFlight) {
      extWheelTimer = setTimeout(flushExtWheelBatch, 32);
    }
  }, { passive: false });

  el.extOverlay?.addEventListener('keydown', (e) => {
    if (!st.extView || !st.cdpRunning) return;
    if (e.metaKey || e.ctrlKey) return;
    e.preventDefault();
    const mods = getEventModifiers(e);
    if (e.key.length === 1 && !e.altKey) {
      bpApi('/api/preview/cdp/extensions/view/input', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ kind: 'text', text: e.key }),
      }).catch(() => {});
    } else {
      bpApi('/api/preview/cdp/extensions/view/input', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ kind: 'key', key: e.key, code: e.code, keyCode: e.keyCode || 0, modifiers: mods }),
      }).catch(() => {});
    }
  });

  el.cdpStopBtn.addEventListener('click', () => stopChromeSession());

  el.captureBtn.addEventListener('click', async () => {
    if (!st.url) {
      window.toast?.('⚠️ Hãy mở một URL trước để chụp màn hình', 'var(--yellow)');
      return;
    }
    if (st.engine === 'chrome' && st.cdpRunning) {
      setStatus('Đang chụp PNG...', 'busy');
      try {
        const { data } = await bpApi('/api/preview/cdp/screenshot', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: '{}',
        });
        setStatus('Chrome Live', 'ok');
        if (data?.ok && data.data_url) {
          onInsertToChat?.(`Ảnh chụp trang \`${st.url}\`: `, [{ filename: `preview_${Date.now()}.png`, dataUrl: data.data_url }]);
          window.toast?.('📸 Đã đính kèm ảnh chụp màn hình vào AI Chat');
        }
      } catch (err) {
        setStatus(err.message, 'err');
      }
    } else {
      window.toast?.('ℹ️ Đang chuyển sang Chrome mode để chụp ảnh pixel-exact...', 'var(--accent)');
      await openUrl(st.url, { forceEngine: 'chrome' });
    }
  });

  el.consoleBtn.addEventListener('click', () => {
    st.consoleOpen = !st.consoleOpen;
    renderConsolePopout();
    syncToolbarUi();
  });
  el.commentsBtn.addEventListener('click', () => {
    st.drawerOpen = !st.drawerOpen;
    renderCommentsDrawer();
    syncToolbarUi();
  });
  el.sendAllTop.addEventListener('click', () => sendAllComments({ sendNow: true }));

  // Chrome Stream Pointer, Coalesced Wheel, Light Hover & Keyboard Events
  function pumpHoverInspect() {
    if (hoverInFlight || !hoverPending || !st.selectMode || st.engine !== 'chrome' || !st.cdpRunning || st.disposed) return;
    const pt = hoverPending;
    hoverPending = null;
    hoverInFlight = true;
    bpApi('/api/preview/cdp/inspect', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ x: pt.x, y: pt.y, light: true }),
    }).then(({ data }) => {
      if (!st.disposed && st.selectMode && !st.popover && data?.ok && data.element) {
        showCdpHover(data.element, '');
      }
    }).catch(() => {}).finally(() => {
      hoverInFlight = false;
      if (hoverPending && st.selectMode && !st.disposed) {
        clearTimeout(hoverCooldownTimer);
        hoverCooldownTimer = setTimeout(pumpHoverInspect, 30);
      }
    });
  }

  let mainMouseDown = false;
  let mainDownBtn = 'left';
  let mainMoveLastTs = 0;

  el.cdpOverlay.addEventListener('mousedown', (e) => {
    if (e.target.closest('[data-cdp-pin-id]')) return;
    if (!st.cdpRunning || st.engine !== 'chrome' || st.selectMode) return;
    if (spacePanActive || e.button === 1) return;
    e.preventDefault();
    el.cdpOverlay.focus();
    mainMouseDown = true;
    mainDownBtn = mapMouseButton(e.button);
    const pt = clientToCdpCoords(e.clientX, e.clientY);
    bpApi('/api/preview/cdp/input', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        kind: 'mousedown',
        x: pt.x,
        y: pt.y,
        button: mainDownBtn,
        buttons: e.buttons || (mainDownBtn === 'right' ? 2 : 1),
        clickCount: e.detail || 1,
        modifiers: getEventModifiers(e),
      }),
    }).catch(() => {});

    const onMainUp = (ev) => {
      window.removeEventListener('mouseup', onMainUp);
      if (!mainMouseDown) return;
      mainMouseDown = false;
      const upPt = clientToCdpCoords(ev.clientX, ev.clientY);
      bpApi('/api/preview/cdp/input', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          kind: 'mouseup',
          x: upPt.x,
          y: upPt.y,
          button: mainDownBtn,
          clickCount: ev.detail || 1,
          modifiers: getEventModifiers(ev),
        }),
      }).catch(() => {});
      setTimeout(syncCdpMetadata, 450);
      if (st.comments.length) {
        clearTimeout(pinSyncTimer);
        pinSyncTimer = setTimeout(refreshCdpPinRects, 320);
      }
    };
    window.addEventListener('mouseup', onMainUp);
  });

  el.cdpOverlay.addEventListener('mousemove', (e) => {
    if (st.engine !== 'chrome' || !st.cdpRunning) return;
    if (st.selectMode) {
      if (st.popover) return;
      hoverPending = clientToCdpCoords(e.clientX, e.clientY);
      if (!hoverInFlight) pumpHoverInspect();
      return;
    }
    const now = performance.now();
    const minGap = mainMouseDown ? 24 : 70;
    if (now - mainMoveLastTs < minGap) return;
    mainMoveLastTs = now;
    const pt = clientToCdpCoords(e.clientX, e.clientY);
    bpApi('/api/preview/cdp/input', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        kind: 'mousemove',
        x: pt.x,
        y: pt.y,
        buttons: mainMouseDown ? (e.buttons || (mainDownBtn === 'right' ? 2 : 1)) : 0,
        modifiers: getEventModifiers(e),
      }),
    }).catch(() => {});
  });

  el.cdpOverlay.addEventListener('contextmenu', (e) => {
    if (!st.selectMode && st.cdpRunning && st.engine === 'chrome') {
      e.preventDefault();
    }
  });

  el.cdpOverlay.addEventListener('mouseleave', () => {
    hoverPending = null;
    if (st.selectMode && !st.popover) hideCdpHover();
  });

  async function inspectCdpPoint(x, y, openPop = false, stageX = 0, stageY = 0) {
    try {
      const { data } = await bpApi('/api/preview/cdp/inspect', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ x, y, light: !openPop }),
      });
      if (st.disposed || !data?.ok || !data.element) return;
      showCdpHover(data.element, openPop ? '#f97316' : '');
      if (openPop) {
        openCommentPopover(data.element, stageX, stageY);
      }
    } catch (_) {}
  }

  el.cdpOverlay.addEventListener('click', async (e) => {
    if (e.target.closest('[data-cdp-pin-id]')) return;
    if (!st.cdpRunning || st.engine !== 'chrome' || !st.selectMode) return;
    const pt = clientToCdpCoords(e.clientX, e.clientY);
    e.preventDefault();
    e.stopPropagation();
    hoverPending = null;
    const stageRect = el.stage.getBoundingClientRect();
    await inspectCdpPoint(pt.x, pt.y, true, e.clientX - stageRect.left, e.clientY - stageRect.top);
  });

  function flushWheelBatch() {
    wheelTimer = null;
    if (wheelInFlight || !wheelAccum.has || !st.cdpRunning || st.engine !== 'chrome' || st.disposed) return;
    const payload = {
      kind: 'wheel',
      x: wheelAccum.x,
      y: wheelAccum.y,
      deltaX: wheelAccum.dx,
      deltaY: wheelAccum.dy,
    };
    wheelAccum.dx = 0;
    wheelAccum.dy = 0;
    wheelAccum.has = false;
    wheelInFlight = true;
    bpApi('/api/preview/cdp/input', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }).catch(() => {}).finally(() => {
      wheelInFlight = false;
      if (wheelAccum.has && !st.disposed) {
        flushWheelBatch();
      } else if (st.comments.length) {
        clearTimeout(pinSyncTimer);
        pinSyncTimer = setTimeout(refreshCdpPinRects, 260);
      }
    });
  }

  el.cdpOverlay.addEventListener('wheel', (e) => {
    if (!st.cdpRunning || st.engine !== 'chrome') return;
    if ((e.ctrlKey || e.metaKey) && isCanvasActive()) {
      e.preventDefault();
      e.stopPropagation();
      handleCanvasWheelZoom(e);
      return;
    }
    e.preventDefault();
    const pt = clientToCdpCoords(e.clientX, e.clientY);
    wheelAccum.dx += e.deltaX;
    wheelAccum.dy += e.deltaY;
    wheelAccum.x = pt.x;
    wheelAccum.y = pt.y;
    wheelAccum.has = true;
    if (!wheelTimer && !wheelInFlight) {
      wheelTimer = setTimeout(flushWheelBatch, 32);
    }
  }, { passive: false });

  el.cdpOverlay.addEventListener('keydown', (e) => {
    if (!st.cdpRunning || st.engine !== 'chrome' || st.selectMode) return;
    if (e.metaKey || e.ctrlKey) return;
    e.preventDefault();
    if (e.key.length === 1 && !e.altKey) {
      bpApi('/api/preview/cdp/input', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ kind: 'text', text: e.key }),
      }).catch(() => {});
    } else {
      bpApi('/api/preview/cdp/input', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          kind: 'key', key: e.key, code: e.code, keyCode: e.keyCode || 0, modifiers: getEventModifiers(e),
        }),
      }).catch(() => {});
    }
  });

  // Keyboard shortcuts: Alt+C (Select & Comment), Space (hold to pan canvas), Esc
  const onKeyDown = (e) => {
    if (st.disposed || !hostEl.isConnected) return;
    if (e.code === 'Space' && !e.repeat && isCanvasActive()) {
      const tag = (e.target?.tagName || '').toLowerCase();
      if (tag !== 'input' && tag !== 'textarea' && tag !== 'select' && !e.target?.isContentEditable) {
        if (hostEl.contains(e.target) || e.target === document.body) {
          e.preventDefault();
          setSpacePan(true);
        }
      }
    } else if (e.altKey && !e.metaKey && !e.ctrlKey && e.key.toLowerCase() === 'c') {
      if (st.url) {
        e.preventDefault();
        setSelectMode(!st.selectMode);
      }
    } else if (e.key === 'Escape' && st.popover) {
      hidePopover();
    } else if (e.key === 'Escape' && st.selectMode) {
      setSelectMode(false);
    }
  };
  const onKeyUp = (e) => {
    if (e.code === 'Space') setSpacePan(false);
  };
  const onWindowBlur = () => setSpacePan(false);
  document.addEventListener('keydown', onKeyDown);
  document.addEventListener('keyup', onKeyUp);
  window.addEventListener('blur', onWindowBlur);

  const resizeObs = typeof ResizeObserver !== 'undefined'
    ? new ResizeObserver(() => {
        if (st.disposed) return;
        applyViewportGeometry();
      })
    : null;
  resizeObs?.observe(el.stage);

  // Initial boot
  syncToolbarUi();
  refreshDiscovery().then(() => {
    if (st.disposed) return;
    if (st.url) {
      openUrl(st.url);
    } else {
      renderLauncher();
    }
  });

  return {
    openUrl,
    setSelectMode,
    getState: () => ({ url: st.url, engine: st.engine, commentsCount: st.comments.length, title: st.displayTitle }),
    destroy({ stopChrome = false } = {}) {
      st.disposed = true;
      navToken += 1;
      if (activeResizeCleanup) activeResizeCleanup();
      if (activePanCleanup) activePanCleanup();
      if (activeSashCleanup) activeSashCleanup();
      document.body.style.cursor = '';
      document.body.style.userSelect = '';
      setSpacePan(false);
      detachCdpStream();
      detachExtViewStream();
      clearTimeout(hoverCooldownTimer);
      clearTimeout(wheelTimer);
      clearTimeout(extWheelTimer);
      clearTimeout(pinSyncTimer);
      window.removeEventListener('message', onWindowMessage);
      document.removeEventListener('click', onDocClick);
      document.removeEventListener('keydown', onKeyDown);
      document.removeEventListener('keyup', onKeyUp);
      window.removeEventListener('blur', onWindowBlur);
      resizeObs?.disconnect();
      if (stopChrome && st.cdpRunning) {
        stopChromeSession({ silent: true });
      }
    },
  };
}
