// SoftwareFactory — Tools, Plugins & MCP Hub UI (Antigravity / Codex-inspired)
// Zero external dependencies; talks to /api/tools* with Auth + CSRF headers.

const CSRF_HEADER = { 'X-SF-Requested-With': 'SoftwareFactory' };

const state = {
  data: null,
  loading: false,
  view: 'all',          // all | connected | mcp | plugins | cli | catalog
  category: 'all',
  agentFilter: '',      // '' or agent_id
  search: '',
  selectedId: '',
  drawerTab: 'overview', // overview | profiles | config | sync
  testingId: '',
  testingProfileKey: '',
  syncingKey: '',
  editingProfileId: '',  // '' = none, '__new__' = adding new profile, or existing profile_id
  tgAuth: {
    flowId: '',
    phone: '',
    needs2fa: false,
    codeExpired: false,
    hint: '',
    busy: false,
    resending: false,
    targetProfileId: '',
    allowWrite: true,
    autoCreateAfterOtp: true,
  },
  tgBotCreate: {
    busy: false,
    name: 'SoftwareFactory Agent',
    username: 'sf_factory_agent_bot',
    bootstrapFactory: true,
    lastResult: null,
  },
  tgAgent: {
    busy: false,
    status: null,
  },
  docker: {
    status: null,
    busy: false,
    action: '',
    savingPolicy: false,
    savingProject: '',
  },
  gmailAuth: {
    busy: false,
    savingApp: false,
    editingApp: false,
    scopesMode: 'workspace_full',
    allowSend: true,
    allowWorkspaceWrite: true,
    label: '',
    scope: 'global',
    projects: '',
    setDefault: false,
    lastAuthUrl: '',
    togglingProfileId: '',
  },
  modalOpen: false,
  modalTab: 'mcp',       // mcp | cli | import
};

let _gmailOauthListenerBound = false;
let _lastGmailOauthEventTs = 0;

function ensureGmailOauthListeners() {
  if (_gmailOauthListenerBound) return;
  _gmailOauthListenerBound = true;

  const handlePayload = async (payload) => {
    if (!payload || payload.type !== 'sf_gmail_oauth_result') return;
    const ts = Number(payload.ts || 0);
    if (ts && ts <= _lastGmailOauthEventTs) return;
    if (ts) _lastGmailOauthEventTs = ts;

    state.gmailAuth.busy = false;
    state.gmailAuth.lastAuthUrl = '';
    if (payload.ok) {
      const modeTxt = payload.allow_send ? 'Đọc & Gửi ON' : 'Read-Only';
      showToast(`✓ Đã kết nối Gmail ${payload.email || payload.label || ''} (${modeTxt})!`, 'var(--green)');
      await loadToolsPage(false);
    } else {
      showToast(payload.error || 'Kết nối Google OAuth thất bại', 'var(--red)');
      renderToolsHub();
    }
  };

  window.addEventListener('message', (ev) => {
    if (ev.origin !== window.location.origin) return;
    if (ev.data && ev.data.type === 'sf_gmail_oauth_result') {
      handlePayload(ev.data);
    }
  });

  window.addEventListener('storage', (ev) => {
    if (ev.key !== 'sf_gmail_oauth_event' || !ev.newValue) return;
    try {
      const parsed = JSON.parse(ev.newValue);
      handlePayload(parsed);
    } catch (_) {
      // ignore malformed storage event
    }
  });
}

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function showToast(msg, color) {
  if (typeof window.toast === 'function') window.toast(msg, color);
}

async function copyText(text) {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      const ta = document.createElement('textarea');
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      ta.remove();
    }
    showToast('Đã copy vào clipboard');
  } catch (_) {
    showToast('Không thể copy tự động', 'var(--yellow)');
  }
}

async function apiJson(url, opts = {}) {
  const headers = { ...CSRF_HEADER, ...(opts.headers || {}) };
  const res = await fetch(url, { ...opts, headers, credentials: 'same-origin' });
  if (res.status === 401) {
    window.location.href = '/login';
    throw new Error('Unauthorized');
  }
  const text = await res.text();
  try {
    return text ? JSON.parse(text) : { ok: res.ok, status: res.status };
  } catch (_) {
    return { ok: false, error: text || `HTTP ${res.status}`, status: res.status };
  }
}

// ── Crisp Brand / Kind Inline SVGs ──────────────────────────────────────

const ICONS = {
  cloudflare: `<svg viewBox="0 0 24 24" fill="none"><path d="M16.6 15.8H7.1a3.2 3.2 0 0 1-.4-6.38A4.6 4.6 0 0 1 15.6 8.3a3.5 3.5 0 0 1 1 6.95" stroke="#f38020" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/><path d="M18.2 15.8h1.3a2.2 2.2 0 0 0 .3-4.38" stroke="#faad3f" stroke-width="2" stroke-linecap="round"/></svg>`,
  gdrive: `<svg viewBox="0 0 24 24" fill="none"><path d="M8.5 4h7l6 10.5h-7L8.5 4Z" stroke="#fbbc04" stroke-width="1.8" stroke-linejoin="round"/><path d="M2.5 14.5 8.5 4l3.5 6-6 10.5-3.5-6Z" stroke="#34a853" stroke-width="1.8" stroke-linejoin="round"/><path d="M6 20.5h12l3.5-6h-12L6 20.5Z" stroke="#4285f4" stroke-width="1.8" stroke-linejoin="round"/></svg>`,
  gmail: `<svg viewBox="0 0 24 24" fill="none"><rect x="3" y="5" width="18" height="14" rx="2.5" stroke="#ea4335" stroke-width="1.8"/><path d="M4 6.8 12 13l8-6.2" stroke="#ea4335" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/><path d="M3 16.5V7.5" stroke="#4285f4" stroke-width="2" stroke-linecap="round"/><path d="M21 16.5V7.5" stroke="#34a853" stroke-width="2" stroke-linecap="round"/></svg>`,
  gworkspace: `<svg viewBox="0 0 24 24" fill="none"><rect x="3" y="4" width="18" height="16" rx="3" stroke="#4285f4" stroke-width="1.8"/><path d="M7 9h10M7 13h7M7 17h4" stroke="#34a853" stroke-width="1.8" stroke-linecap="round"/></svg>`,
  github: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M15 22v-4a4.8 4.8 0 0 0-1-3.5c3 0 6-2 6-5.5.08-1.25-.27-2.48-1-3.5.28-1.15.28-2.35 0-3.5 0 0-1 0-3 1.5-2.64-.5-5.36-.5-8 0C6 2 5 2 5 2c-.3 1.15-.3 2.35 0 3.5A5.4 5.4 0 0 0 4 9c0 3.5 3 5.5 6 5.5-.39.49-.68 1.05-.85 1.65-.17.6-.22 1.23-.15 1.85v4"/><path d="M9 18c-4.51 2-5-2-7-2"/></svg>`,
  chrome: `<svg viewBox="0 0 24 24" fill="none"><circle cx="12" cy="12" r="9" stroke="#4285f4" stroke-width="1.8"/><circle cx="12" cy="12" r="3.5" stroke="#ea4335" stroke-width="1.8"/><path d="M12 8.5h8.2M8.97 13.75 4.8 6.5M15.03 13.75 10.9 21" stroke="#34a853" stroke-width="1.6" stroke-linecap="round"/></svg>`,
  playwright: `<svg viewBox="0 0 24 24" fill="none"><path d="M4 7c0-1.1.9-2 2-2h5v9a5 5 0 0 1-7-4.5V7Z" stroke="#2ead33" stroke-width="1.8"/><path d="M20 9c0-1.1-.9-2-2-2h-5v9a5 5 0 0 0 7-4.5V9Z" stroke="#e25555" stroke-width="1.8"/></svg>`,
  docker: `<svg viewBox="0 0 24 24" fill="none" stroke="#2496ed" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="10" width="3" height="3"/><rect x="8" y="10" width="3" height="3"/><rect x="12" y="10" width="3" height="3"/><rect x="8" y="6" width="3" height="3"/><rect x="12" y="6" width="3" height="3"/><path d="M2 13h16.5c.8 0 1.8-.3 2.5-1-.3 2.5-1.4 6-6.5 6H7c-3 0-5-2-5-5Z"/></svg>`,
  database: `<svg viewBox="0 0 24 24" fill="none" stroke="#58a6ff" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v14c0 1.66 3.58 3 8 3s8-1.34 8-3V5"/><path d="M4 12c0 1.66 3.58 3 8 3s8-1.34 8-3"/></svg>`,
  supabase: `<svg viewBox="0 0 24 24" fill="none"><path d="M13 3 5 14h6.5L11 21l8-11h-6.5L13 3Z" stroke="#3ecf8e" stroke-width="1.9" stroke-linejoin="round"/></svg>`,
  vercel: `<svg viewBox="0 0 24 24" fill="none"><path d="M12 4 21 19H3L12 4Z" stroke="currentColor" stroke-width="1.9" stroke-linejoin="round"/></svg>`,
  folder: `<svg viewBox="0 0 24 24" fill="none" stroke="#d29922" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7Z"/></svg>`,
  docs: `<svg viewBox="0 0 24 24" fill="none" stroke="#39d2c0" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2Z"/><path d="M9 7h6M9 11h4"/></svg>`,
  figma: `<svg viewBox="0 0 24 24" fill="none" stroke="#a259ff" stroke-width="1.8"><path d="M9 3h3v6H9a3 3 0 0 1 0-6Z"/><path d="M12 3h3a3 3 0 0 1 0 6h-3V3Z"/><path d="M9 9h3v6H9a3 3 0 0 1 0-6Z"/><circle cx="15" cy="12" r="3"/><path d="M9 15h3v3a3 3 0 1 1-3-3Z"/></svg>`,
  notion: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"><rect x="4" y="4" width="16" height="16" rx="2"/><path d="M9 16V8l6 8V8"/></svg>`,
  linear: `<svg viewBox="0 0 24 24" fill="none" stroke="#5e6ad2" stroke-width="1.9" stroke-linecap="round"><circle cx="12" cy="12" r="8"/><path d="m7 17 10-10M6 13l7-7M11 18l7-7"/></svg>`,
  slack: `<svg viewBox="0 0 24 24" fill="none" stroke="#e01e5a" stroke-width="1.8" stroke-linecap="round"><path d="M6 15a2 2 0 1 1 0-4h4v2a2 2 0 0 1-2 2H6Z"/><path d="M15 6a2 2 0 1 1 4 0v4h-2a2 2 0 0 1-2-2V6Z"/><path d="M18 15a2 2 0 1 1-4 0v-4h2a2 2 0 0 1 2 2v2Z"/><path d="M9 18a2 2 0 1 1-4 0v-4h2a2 2 0 0 1 2 2v2Z"/></svg>`,
  telegram: `<svg viewBox="0 0 24 24" fill="none" stroke="#2aabee" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m21 4-3 16-6-4-3 3v-5l10-8-12 6-4-2L21 4Z"/></svg>`,
  globe: `<svg viewBox="0 0 24 24" fill="none" stroke="#58a6ff" stroke-width="1.8"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/></svg>`,
  mcp: `<svg viewBox="0 0 24 24" fill="none" stroke="#bc8cff" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22v-5"/><path d="M9 8V2"/><path d="M15 8V2"/><path d="M18 8v5a4 4 0 0 1-4 4h-4a4 4 0 0 1-4-4V8Z"/></svg>`,
  plugin: `<svg viewBox="0 0 24 24" fill="none" stroke="#39d2c0" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M19.4 13a2 2 0 0 0 0-4h-1.4V6a2 2 0 0 0-2-2h-3V2.6a2 2 0 0 0-4 0V4H6a2 2 0 0 0-2 2v3h1.4a2 2 0 0 1 0 4H4v3a2 2 0 0 0 2 2h3v-1.4a2 2 0 0 1 4 0V18h3a2 2 0 0 0 2-2v-3h1.4Z"/></svg>`,
  tool: `<svg viewBox="0 0 24 24" fill="none" stroke="#f0883e" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76Z"/></svg>`,
};

function renderEmblem(key, lg = false) {
  const svg = ICONS[key] || ICONS.mcp;
  return `<span class="th-emblem${lg ? ' lg' : ''}">${svg}</span>`;
}

function kindLabel(kind) {
  return {
    mcp: 'MCP',
    hybrid: 'CLI + MCP',
    plugin: 'Plugin',
    cli_tool: 'CLI Tool',
    skill: 'Skill',
  }[kind] || kind;
}

// ── Data Loading & Badge Sync ────────────────────────────────────────────

export function updateToolsNavBadge(data) {
  const badge = document.getElementById('nav-tools-badge');
  if (!badge || !data || !data.summary) return;
  const s = data.summary;
  badge.textContent = `${s.connected || 0}/${s.total || 0}`;
}

export async function loadToolsPage(force = false) {
  ensureGmailOauthListeners();
  const root = document.getElementById('tools-hub-root');
  if (!root) return;
  if (!state.data) {
    root.innerHTML = '<div class="loading"><span class="spinner"></span> Đang quét MCP, Plugins & CLI Tools trên máy…</div>';
  }
  state.loading = true;
  try {
    const data = await apiJson('/api/tools');
    if (data && data.ok === false) {
      throw new Error(data.error || 'Failed to load tools');
    }
    state.data = data;
    updateToolsNavBadge(data);
    renderToolsHub();
    loadDockerStatus(Boolean(force));
    if (force && data.summary) {
      showToast(`Đã quét ${data.summary.total} connectors · ${data.summary.connected} đang kết nối`);
    }
  } catch (err) {
    root.innerHTML = `<div class="th-empty">Không thể tải Tools & MCP: ${esc(err.message)}</div>`;
  } finally {
    state.loading = false;
  }
}

function getFilteredConnectors() {
  const list = (state.data && state.data.connectors) || [];
  const q = state.search.trim().toLowerCase();

  return list.filter((c) => {
    if (state.view === 'connected' && !(c.installed || (c.enabled && c.status !== 'available'))) return false;
    if (state.view === 'mcp' && !(c.kind === 'mcp' || (c.kind === 'hybrid' && c.mcp))) return false;
    if (state.view === 'plugins' && !(c.kind === 'plugin' || (c.plugin_skills && c.plugin_skills.length))) return false;
    if (state.view === 'cli' && !(c.kind === 'cli_tool' || c.kind === 'hybrid')) return false;
    if (state.view === 'catalog' && c.installed) return false;

    if (state.category !== 'all' && c.category !== state.category) return false;
    if (state.agentFilter) {
      const b = c.agent_bindings && c.agent_bindings[state.agentFilter];
      if (!b || !b.installed) return false;
    }
    if (q) {
      const hay = [
        c.name, c.id, c.provider, c.short_desc, c.description, c.kind, c.category,
        ...(c.capabilities || []), ...(c.binaries || []), ...(c.plugin_skills || []),
      ].join(' ').toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

// ── Main Page Render ─────────────────────────────────────────────────────

function renderToolsHub() {
  const root = document.getElementById('tools-hub-root');
  if (!root || !state.data) return;

  const d = state.data;
  const s = d.summary || {};
  const all = d.connectors || [];
  const filtered = getFilteredConnectors();

  const counts = {
    all: all.length,
    connected: all.filter((c) => c.installed || (c.enabled && c.status !== 'available')).length,
    mcp: all.filter((c) => c.kind === 'mcp' || (c.kind === 'hybrid' && c.mcp)).length,
    plugins: all.filter((c) => c.kind === 'plugin' || (c.plugin_skills && c.plugin_skills.length)).length,
    cli: all.filter((c) => c.kind === 'cli_tool' || c.kind === 'hybrid').length,
    catalog: all.filter((c) => !c.installed).length,
  };

  const viewTabs = [
    { id: 'all', label: 'Tất cả', cnt: counts.all },
    { id: 'connected', label: 'Đã kết nối', cnt: counts.connected },
    { id: 'mcp', label: 'MCP Servers', cnt: counts.mcp },
    { id: 'plugins', label: 'Plugins & Skills', cnt: counts.plugins },
    { id: 'cli', label: 'CLI & Drivers', cnt: counts.cli },
    { id: 'catalog', label: 'Kho mở rộng', cnt: counts.catalog },
  ];

  const targetAgents = d.target_agents || [];

  root.innerHTML = `
    <div class="th-page">
      <div class="th-header">
        <div>
          <h2>🔌 Tools, Plugins &amp; MCP</h2>
          <div class="th-sub">
            Công cụ tay chân cho SoftwareFactory Agents · ${s.connected || 0} đang kết nối · ${s.mcp_count || 0} MCP · ${s.plugin_count || 0} plugins · ${esc(d.host || 'localhost')}
          </div>
        </div>
        <div class="th-header-actions">
          <button type="button" class="btn btn-sm" id="th-rescan-btn">↻ Rescan Host</button>
          <button type="button" class="btn btn-sm" id="th-import-btn">{ } Import MCP JSON</button>
          <button type="button" class="btn btn-sm btn-primary" id="th-add-btn">+ Thêm MCP / Tool</button>
        </div>
      </div>

      <div class="th-agents-strip" aria-label="Host AI CLI Sync">
        <span class="th-agents-label">Đồng bộ AI CLI:</span>
        ${targetAgents.map((ag) => `
          <button type="button" class="th-agent-pill ${state.agentFilter === ag.id ? 'is-active' : ''}" data-agent-filter="${esc(ag.id)}" title="${esc(ag.config_path)}">
            <span class="th-agent-dot ${ag.connector_count > 0 ? 'is-on' : ''}"></span>
            <span>${esc(ag.label)}</span>
            <span class="th-cnt">${ag.connector_count}</span>
          </button>
        `).join('')}
        ${state.agentFilter ? `<button type="button" class="btn btn-xs" id="th-clear-agent">✕ Bỏ lọc</button>` : ''}
      </div>

      <div class="th-toolbar">
        <div class="th-toolbar-top">
          <div class="th-segmented" role="tablist">
            ${viewTabs.map((t) => `
              <button type="button" class="th-seg-btn ${state.view === t.id ? 'is-active' : ''}" data-view="${t.id}">
                <span>${esc(t.label)}</span>
                <span class="th-seg-cnt">${t.cnt}</span>
              </button>
            `).join('')}
          </div>
          <div class="th-search-wrap">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
            <input type="text" class="th-search-input" id="th-search-input" placeholder="Tìm Cloudflare, Google Drive, MCP, plugin..." value="${esc(state.search)}">
          </div>
        </div>

        <div class="th-cats">
          ${(d.categories || []).map((cat) => `
            <button type="button" class="th-cat-chip ${state.category === cat.id ? 'is-active' : ''}" data-cat="${esc(cat.id)}">${esc(cat.label)}</button>
          `).join('')}
        </div>
      </div>

      <div id="th-cards-region">
        ${renderCardsRegionHtml(filtered, targetAgents)}
      </div>
    </div>

    <div class="th-drawer-backdrop ${state.selectedId ? 'is-open' : ''}" id="th-drawer-backdrop"></div>
    <aside class="th-drawer ${state.selectedId ? 'is-open' : ''}" id="th-drawer" aria-label="Connector Inspector">
      ${state.selectedId ? renderDrawerHtml() : ''}
    </aside>

    ${state.modalOpen ? renderAddModalHtml() : ''}
  `;

  bindMainEvents(root);
}

function renderCardsRegionHtml(filtered, targetAgents) {
  if (!filtered.length) {
    return `
      <div class="th-empty">
        <div style="font-size:14px;font-weight:600;color:var(--text);margin-bottom:6px">Không tìm thấy connector phù hợp</div>
        <div style="font-size:12.5px;margin-bottom:12px">Thử xoá bộ lọc hoặc thêm mới một MCP server / CLI tool tuỳ chỉnh.</div>
        <button type="button" class="btn btn-sm btn-primary" id="th-empty-add">+ Thêm MCP / Tool mới</button>
      </div>
    `;
  }
  return `
    <div class="th-grid">
      ${filtered.map((c) => renderCardHtml(c, targetAgents)).join('')}
    </div>
  `;
}

function bindCardsRegionEvents(region) {
  if (!region) return;
  region.querySelector('#th-empty-add')?.addEventListener('click', () => { state.modalOpen = true; state.modalTab = 'mcp'; renderToolsHub(); });
  region.querySelectorAll('[data-stop-card]').forEach((el) => {
    el.addEventListener('click', (e) => e.stopPropagation());
  });
  region.querySelectorAll('[data-open-id]').forEach((card) => {
    card.addEventListener('click', () => {
      state.selectedId = card.dataset.openId;
      state.editingProfileId = '';
      state.drawerTab = 'overview';
      if (state.selectedId === 'docker') loadDockerStatus(true);
      renderToolsHub();
    });
  });
  region.querySelectorAll('[data-open-btn]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.selectedId = btn.dataset.openBtn;
      state.editingProfileId = '';
      const c = getSelectedConnector();
      if (c && c.id === 'docker') {
        loadDockerStatus(true);
        state.drawerTab = c.installed ? 'overview' : 'config';
      } else if (c && (c.id === 'telegram_bot' || c.id === 'telegram_mtproto' || c.id === 'gmail_mcp' || c.supports_gmail_oauth || c.profile_count > 0)) {
        state.drawerTab = 'profiles';
      } else {
        state.drawerTab = (c && !c.installed) ? 'config' : 'overview';
      }
      renderToolsHub();
    });
  });
  region.querySelectorAll('[data-toggle-id]').forEach((cb) => {
    cb.addEventListener('change', async () => {
      const cid = cb.dataset.toggleId;
      const enabled = cb.checked;
      try {
        const res = await apiJson('/api/tools/config', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ connector_id: cid, enabled }),
        });
        if (res.ok) {
          showToast(enabled ? 'Đã bật connector' : 'Đã tắt connector');
          await loadToolsPage(false);
        } else {
          showToast(res.error || 'Lỗi cập nhật trạng thái', 'var(--red)');
          cb.checked = !enabled;
        }
      } catch (err) {
        cb.checked = !enabled;
        showToast(err?.message || 'Lỗi cập nhật trạng thái', 'var(--red)');
      }
    });
  });
  region.querySelectorAll('[data-quick-test]').forEach((btn) => {
    btn.addEventListener('click', () => runConnectorTest(btn.dataset.quickTest, true));
  });
  region.querySelectorAll('[data-docker-quick]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const act = btn.dataset.dockerQuick;
      if (act === 'start') runDockerStart();
      else if (act === 'stop') runDockerStop();
    });
  });
}

function renderCardHtml(c, targetAgents) {
  const boundShorts = targetAgents
    .filter((ag) => c.agent_bindings && c.agent_bindings[ag.id] && c.agent_bindings[ag.id].installed && !c.agent_bindings[ag.id].disabled)
    .map((ag) => ag.short);

  const isSelected = state.selectedId === c.id;
  const isTesting = state.testingId === c.id;
  const dk = c.id === 'docker' ? state.docker.status : null;
  const dkRunning = Boolean(dk && (dk.state === 'running' || dk.state === 'starting'));
  const dkBusy = c.id === 'docker' && state.docker.busy;
  const cardStatusDot = c.id === 'docker' && dk
    ? (dk.state === 'running' ? 'connected' : dk.state === 'starting' ? 'warn' : 'available')
    : c.status;
  const cardStatusLabel = c.id === 'docker' && dk
    ? (dk.state === 'running' ? 'Daemon Running' : dk.state === 'starting' ? 'Đang khởi động' : dk.state === 'not_installed' ? 'Chưa cài đặt' : 'Daemon Stopped')
    : c.status_label;
  const dkFullAccess = Boolean(dk && dk.policy && dk.policy.factory_full_access);
  const cardStatusHint = c.id === 'docker' && dk
    ? (dk.state === 'running'
      ? `v${dk.server_version || '?'} · ${dk.containers_running || 0}/${dk.containers_total || 0} ctr · ${dk.mem_mb || 0} MB RAM${dkFullAccess ? ' · 🔓 Toàn quyền' : ''}`
      : (dk.storage && !dk.storage.safe_to_start
        ? '⚠ WD_BLACK/DockerData chưa sẵn sàng'
        : (dkFullAccess ? '🔓 Toàn quyền SF · Tự bật khi dự án cần' : 'Bấm ▶ Bật khi dự án cần Docker')))
    : c.status_hint;

  return `
    <article class="th-card ${isSelected ? 'is-selected' : ''} ${!c.enabled && c.installed ? 'is-disabled' : ''}" data-open-id="${esc(c.id)}">
      <div class="th-card-head">
        <div class="th-card-id">
          ${renderEmblem(c.icon_key, false)}
          <div class="th-card-title-wrap">
            <div class="th-card-title">${esc(c.name)}</div>
            <div class="th-card-provider">
              <span class="th-kind-tag kind-${esc(c.kind)}">${esc(kindLabel(c.kind))}</span>
              <span>${esc(c.provider)}</span>
            </div>
          </div>
        </div>
        <label class="th-switch" title="${c.enabled ? 'Đang bật — click để tắt' : 'Đang tắt — click để bật'}" data-stop-card="1">
          <input type="checkbox" ${c.enabled ? 'checked' : ''} data-toggle-id="${esc(c.id)}">
          <span class="th-switch-track"></span>
        </label>
      </div>

      <div class="th-card-desc">${esc(c.short_desc)}</div>

      <div class="th-card-status" title="${esc(cardStatusHint)}">
        <span class="th-status-dot th-status-${esc(cardStatusDot)}"></span>
        <span class="th-status-text">${esc(cardStatusLabel)}</span>
        <span>·</span>
        <span style="overflow:hidden;text-overflow:ellipsis">${esc(cardStatusHint)}</span>
      </div>

      <div class="th-card-foot">
        <div class="th-bound-list">
          ${c.profile_count > 0
            ? `<span class="th-profile-pill">${c.profile_count} ${c.id === 'telegram_bot' ? 'bot' : (c.id === 'gmail_mcp' ? 'gmail' : 'profile')}${c.profile_count > 1 ? 's' : ''}</span>`
            : ''}
          ${boundShorts.length
            ? boundShorts.map((s) => `<span class="th-bound-chip">${esc(s)}</span>`).join('')
            : `<span class="th-bound-chip is-empty">${c.mcp ? 'Chưa sync CLI' : 'Host CLI'}</span>`}
        </div>
        <div class="th-card-actions" data-stop-card="1">
          ${c.id === 'docker' && c.installed ? `
            <button type="button" class="btn btn-xs ${dkRunning ? '' : 'btn-primary'}" data-docker-quick="${dkRunning ? 'stop' : 'start'}" ${dkBusy ? 'disabled' : ''}>
              ${dkBusy ? '⏳' : (dkRunning ? '⏹ Tắt' : '▶ Bật')}
            </button>
          ` : ''}
          <button type="button" class="btn btn-xs" data-quick-test="${esc(c.id)}" ${isTesting ? 'disabled' : ''}>
            ${isTesting ? '⏳' : 'Test'}
          </button>
          <button type="button" class="btn btn-xs ${c.installed ? '' : 'btn-primary'}" data-open-btn="${esc(c.id)}">
            ${c.installed ? 'Cấu hình' : 'Kết nối'}
          </button>
        </div>
      </div>
    </article>
  `;
}

// ── Slide-over Inspector Drawer ──────────────────────────────────────────

function getSelectedConnector() {
  if (!state.data || !state.selectedId) return null;
  return (state.data.connectors || []).find((c) => c.id === state.selectedId) || null;
}

function renderDrawerHtml() {
  const c = getSelectedConnector();
  if (!c) return '';
  const isTesting = state.testingId === c.id;
  const targetAgents = (state.data && state.data.target_agents) || [];
  const pCount = (c.profiles || []).length;
  const hasMcpSync = Boolean(c.mcp && (c.mcp.command || c.mcp.url));
  const activeDrawerTab = (!hasMcpSync && state.drawerTab === 'sync') ? 'overview' : state.drawerTab;

  return `
    <div class="th-drawer-head">
      <div class="th-drawer-head-left">
        ${renderEmblem(c.icon_key, true)}
        <div style="min-width:0">
          <div class="th-drawer-title">
            <span>${esc(c.name)}</span>
            <span class="th-kind-tag kind-${esc(c.kind)}">${esc(kindLabel(c.kind))}</span>
          </div>
          <div class="th-drawer-sub">${esc(c.provider)} · <strong style="color:var(--text)">${esc(c.status_label)}</strong></div>
        </div>
      </div>
      <div style="display:flex;align-items:center;gap:10px;flex-shrink:0">
        <label class="th-switch" title="Bật / Tắt connector">
          <input type="checkbox" ${c.enabled ? 'checked' : ''} data-toggle-id="${esc(c.id)}">
          <span class="th-switch-track"></span>
        </label>
        <button type="button" class="btn btn-xs" id="th-drawer-close" aria-label="Đóng">✕</button>
      </div>
    </div>

    <div class="th-drawer-tabs">
      <button type="button" class="th-drawer-tab ${activeDrawerTab === 'overview' ? 'is-active' : ''}" data-dtab="overview">Tổng quan</button>
      <button type="button" class="th-drawer-tab ${activeDrawerTab === 'profiles' ? 'is-active' : ''}" data-dtab="profiles">
        ${c.id === 'telegram_bot' ? 'Danh sách Bot' : 'Tài khoản'}<span class="th-count-badge">${pCount}</span>
      </button>
      <button type="button" class="th-drawer-tab ${activeDrawerTab === 'config' ? 'is-active' : ''}" data-dtab="config">Cấu hình</button>
      ${hasMcpSync ? `<button type="button" class="th-drawer-tab ${activeDrawerTab === 'sync' ? 'is-active' : ''}" data-dtab="sync">Gắn AI CLI</button>` : ''}
    </div>

    <div class="th-drawer-body">
      ${activeDrawerTab === 'overview' ? renderDrawerOverview(c, isTesting) : ''}
      ${activeDrawerTab === 'profiles' ? renderDrawerProfiles(c) : ''}
      ${activeDrawerTab === 'config' ? renderDrawerConfig(c, targetAgents) : ''}
      ${activeDrawerTab === 'sync' ? renderDrawerSync(c, targetAgents) : ''}
    </div>
  `;
}

function renderDrawerProfiles(c) {
  const profiles = c.profiles || [];
  const isBotConn = c.id === 'telegram_bot';
  const isMtproto = Boolean(c.supports_telegram_otp || c.id === 'telegram_mtproto');
  const isGmail = Boolean(c.supports_gmail_oauth || c.id === 'gmail_mcp');
  const unitName = isBotConn ? 'Bot' : (isGmail ? 'Tài khoản Gmail' : 'Tài khoản / Profile');
  const editing = state.editingProfileId
    ? (state.editingProfileId === '__new__'
      ? { id: '', label: '', scope: 'global', projects: [], notes: '', env_overrides: {}, enabled: true }
      : (profiles.find((p) => p.id === state.editingProfileId) || null))
    : null;

  const editEnvMap = {};
  if (editing) {
    Object.assign(editEnvMap, editing.env_overrides || {});
    if (isGmail) {
      if (!('GMAIL_ALLOW_SEND' in editEnvMap)) editEnvMap.GMAIL_ALLOW_SEND = 'true';
    } else {
      for (const k of (c.env_keys || [])) {
        if (!(k in editEnvMap)) editEnvMap[k] = k === 'TELEGRAM_ALLOW_WRITE' ? 'false' : '';
      }
    }
  }
  const editEnvEntries = Object.entries(editEnvMap);

  const allConnectors = (state.data && state.data.connectors) || [];
  const mtprotoConn = isMtproto ? c : (allConnectors.find((x) => x.id === 'telegram_mtproto') || null);
  const mtprotoProfiles = (mtprotoConn && mtprotoConn.profiles) || [];
  const botConnObj = isBotConn ? c : (allConnectors.find((x) => x.id === 'telegram_bot') || null);
  const botProfiles = (botConnObj && botConnObj.profiles) || [];
  const hasUserMtproto = mtprotoProfiles.some((p) => p.account_type === 'user' && p.enabled);
  const factoryBotProf = botProfiles.find((p) => p.role === 'factory_agent' || p.id === 'softwarefactory_agent') || null;
  const auth = state.tgAuth;
  const botC = state.tgBotCreate;
  const showOtpBox = isMtproto || (isBotConn && !hasUserMtproto);

  const gm = state.gmailAuth;
  const oauthAppReady = Boolean(c.oauth_app_configured);
  const currentRedirectUri = `${window.location.origin}/api/tools/gmail/oauth/callback`;
  const serverRedirectUri = (state.data && state.data.gmail_oauth_redirect_uri) || currentRedirectUri;
  const localRedirectUri = (state.data && state.data.gmail_oauth_local_redirect_uri) || '';
  const showGmailAppForm = isGmail && (!oauthAppReady || gm.editingApp);

  const profilesListHtml = `
    <div class="th-section-box">
      <h4>Danh sách ${esc(unitName)} đã gắn (${profiles.length})</h4>
      ${profiles.length ? profiles.map((p) => {
        const busyTest = state.testingProfileKey === `${c.id}:${p.id}`;
        const busySendToggle = state.gmailAuth.togglingProfileId === p.id;
        const isAgyManaged = p.account_type === 'agy_plugin';
        const lt = p.last_test;
        const typeBadge = isAgyManaged
          ? '<span class="th-profile-pill is-user">Antigravity Plugin</span><span class="th-profile-pill">AGY OAuth</span>'
          : p.account_type === 'gmail_oauth'
            ? (() => {
              const wc = p.workspace_capabilities || {};
              const hasWs = ['drive', 'docs', 'sheets', 'slides', 'calendar'].some((k) => wc[k] && wc[k] !== 'none');
              return `<span class="th-profile-pill is-user">Google OAuth2 (MCP)</span>${p.allow_send ? '<span class="th-profile-pill is-send">Mail Send ON</span>' : '<span class="th-profile-pill is-bot">Mail Read-Only</span>'}${hasWs ? (p.allow_workspace_write ? '<span class="th-profile-pill is-send">Workspace R/W</span>' : '<span class="th-profile-pill is-bot">Workspace RO</span>') : ''}`;
            })()
            : p.account_type === 'user'
              ? '<span class="th-profile-pill is-user">User Account · @BotFather OK</span>'
              : (p.account_type === 'bot_mtproto'
                ? '<span class="th-profile-pill is-bot">Bot MTProto</span>'
                : (p.account_type === 'bot' ? '<span class="th-profile-pill">Bot API</span>' : ''));
        return `
          <div class="th-profile-card ${p.is_default ? 'is-default' : ''}">
            <div class="th-profile-top">
              <div style="min-width:0">
                <div class="th-profile-title">
                  <span class="th-status-dot ${lt ? (lt.status === 'pass' ? 'th-status-connected' : lt.status === 'fail' ? 'th-status-error' : 'th-status-needs_auth') : 'th-status-installed'}"></span>
                  <span>${esc(p.label)}</span>
                  ${p.is_default ? '<span class="ac-tag">Mặc định</span>' : ''}
                  ${typeBadge}
                </div>
                <div class="th-profile-meta">
                  ${p.identity ? `<strong>${esc(p.identity)}</strong> · ` : ''}
                  <span class="mono">${esc(p.id)}</span>
                  ${p.scope === 'projects' && (p.projects || []).length ? ` · Project: <strong>${esc(p.projects.join(', '))}</strong>` : ' · Global'}
                  ${isMtproto ? ` · ${p.allow_write ? '<span style="color:var(--yellow)">Write/@BotFather ON</span>' : 'Read-Only'}` : ''}
                  ${isGmail && p.has_refresh_token ? ' · Auto-refresh token ✓' : ''}
                  ${isGmail && isAgyManaged ? ' · Chạy sẵn trong Antigravity' : ''}
                </div>
                ${lt && lt.message ? `
                  <div class="th-profile-meta" style="color:${lt.status === 'pass' ? 'var(--green)' : lt.status === 'fail' ? 'var(--red)' : 'var(--yellow)'};margin-top:4px">
                    ${esc(lt.message)}
                  </div>
                ` : ''}
                ${lt && lt.hint ? `<div class="th-profile-meta" style="font-size:11px">${esc(lt.hint)}</div>` : ''}
                ${p.notes ? `<div class="th-profile-meta" style="font-size:11px">${esc(p.notes)}</div>` : ''}
              </div>
              <div class="th-profile-actions">
                <button type="button" class="btn btn-xs" data-prof-test="${esc(p.id)}" ${busyTest ? 'disabled' : ''}>${busyTest ? '⏳' : 'Test'}</button>
                ${isGmail && !isAgyManaged ? `
                  <button type="button" class="btn btn-xs" data-gm-send-toggle="${esc(p.id)}" data-gm-next-send="${p.allow_send ? '0' : '1'}" ${busySendToggle ? 'disabled' : ''} title="${p.allow_send ? 'Chuyển tài khoản này sang Read-Only' : 'Cho phép MCP tự gửi & trả lời mail bằng tài khoản này'}">
                    ${busySendToggle ? '⏳' : (p.allow_send ? '🔒 Khoá gửi' : '✉ Bật gửi')}
                  </button>
                  ${['drive', 'docs', 'sheets', 'slides', 'calendar'].some((k) => (p.workspace_capabilities || {})[k] && (p.workspace_capabilities || {})[k] !== 'none') ? `
                    <button type="button" class="btn btn-xs" data-gws-write-toggle="${esc(p.id)}" data-gws-next-write="${p.allow_workspace_write ? '0' : '1'}" ${busySendToggle ? 'disabled' : ''} title="Bật/tắt quyền ghi Drive/Docs/Sheets/Slides/Calendar">
                      ${busySendToggle ? '⏳' : (p.allow_workspace_write ? '🔒 Khoá WS' : '✏ Bật WS ghi')}
                    </button>
                  ` : ''}
                  <button type="button" class="btn btn-xs" data-gm-reauth="${esc(p.id)}" data-gm-hint="${esc(p.identity || '')}" ${gm.busy ? 'disabled' : ''} title="Đăng nhập OAuth lại cho tài khoản này (làm mới token hoặc nâng quyền)">↻ OAuth lại</button>
                ` : ''}
                ${isGmail && isAgyManaged ? `
                  <button type="button" class="btn btn-xs" data-gm-reauth="${esc(p.id)}" data-gm-hint="${esc(p.identity || '')}" ${(!oauthAppReady || gm.busy) ? 'disabled' : ''} title="${oauthAppReady ? 'Đăng nhập Google OAuth để chia sẻ tài khoản này qua Local MCP cho Codex/Claude/Cursor' : 'Lưu Google OAuth App bên dưới trước để nâng cấp sang Local MCP'}">↻ Nâng sang Local OAuth</button>
                ` : ''}
                ${!p.is_default ? `<button type="button" class="btn btn-xs" data-prof-default="${esc(p.id)}">Mặc định</button>` : ''}
                <button type="button" class="btn btn-xs" data-prof-edit="${esc(p.id)}">Sửa</button>
                <button type="button" class="btn btn-xs" data-prof-del="${esc(p.id)}" style="color:var(--red)">Xoá</button>
              </div>
            </div>
          </div>
        `;
      }).join('') : `
        <div style="font-size:12.5px;color:var(--muted);padding:12px 4px">
          Chưa có ${esc(unitName.toLowerCase())} nào. Bấm <strong>+ Thêm ${esc(unitName)}</strong> để gắn tài khoản / bot đầu tiên.
        </div>
      `}
    </div>
  `;

  return `
    ${c.id === 'docker' ? `
      <div class="th-section-box" style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;border-color:var(--accent)">
        <div style="font-size:12px;line-height:1.45;flex:1;min-width:200px">
          <strong>🐳 Nút Bật/Tắt Docker &amp; Quyền dự án</strong> nằm ở tab <strong>Tổng quan</strong>. Profile bên dưới chỉ dùng để gắn <code>DOCKER_HOST</code> mặc định.
        </div>
        <button type="button" class="btn btn-xs btn-primary" data-dtab="overview">Mở Tổng quan</button>
      </div>
    ` : ''}

    <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap">
      <div style="font-size:12.5px;color:var(--muted);line-height:1.45;flex:1;min-width:220px">
        ${isBotConn
          ? 'Tự động tạo Bot qua <strong>@BotFather</strong> bằng 1 bước OTP hoặc quản lý danh sách bot theo từng Project.'
          : isGmail
            ? 'Kết nối <strong>nhiều tài khoản Gmail khác nhau</strong> qua Google OAuth2 (PKCE). Agent gọi MCP có thể chọn tài khoản theo <code>account</code> hoặc gắn mặc định theo Project.'
            : `Quản lý nhiều ${esc(unitName.toLowerCase())} cho <strong>${esc(c.name)}</strong>. Mỗi profile có thể gắn riêng theo từng Project hoặc đặt làm mặc định.`}
      </div>
      <button type="button" class="btn btn-xs ${(isBotConn || isGmail) ? '' : 'btn-primary'}" id="th-prof-add-btn">
        ${isBotConn ? '+ Gắn bot có sẵn (thủ công)' : (isGmail ? '+ Thêm thủ công' : `+ Thêm ${esc(unitName)}`)}
      </button>
    </div>

    ${(isGmail && profiles.length > 0) ? profilesListHtml : ''}

    ${isGmail ? `
      <div class="th-gmail-oauth-box">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
          <h4>🔐 Kết nối Gmail bằng Google OAuth2 (Nhiều tài khoản)</h4>
          ${oauthAppReady
            ? `<span class="th-profile-pill is-user">✓ OAuth App sẵn sàng</span>`
            : `<span class="th-profile-pill is-bot">Bước 1: Lưu Google OAuth Client (chỉ 1 lần)</span>`}
        </div>

        ${oauthAppReady && !gm.editingApp ? `
          <div class="th-gmail-app-bar">
            <div style="min-width:0;flex:1">
              <div style="font-size:12px;font-weight:600;color:var(--text)">Google Cloud OAuth App đã cấu hình</div>
              <div class="mono" style="font-size:11px;color:var(--muted);overflow:hidden;text-overflow:ellipsis">${esc(c.oauth_client_id_preview || 'GOOGLE_CLIENT_ID set')}</div>
            </div>
            <div style="display:flex;gap:6px;flex-shrink:0">
              <button type="button" class="btn btn-xs" data-copy-text="${esc(serverRedirectUri)}">Copy Redirect URI</button>
              <button type="button" class="btn btn-xs" id="th-gm-edit-app-btn">Đổi OAuth App</button>
            </div>
          </div>
        ` : ''}

        ${showGmailAppForm ? `
          <form id="th-gm-app-form" class="th-section-box" style="margin:0;display:flex;flex-direction:column;gap:9px;background:var(--bg)">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
              <strong style="font-size:12.5px">Thiết lập 1 lần duy nhất (sau đó mọi lần đều 1-click)</strong>
              ${oauthAppReady ? `<button type="button" class="btn btn-xs" id="th-gm-cancel-app-btn">✕ Đóng</button>` : ''}
            </div>
            <div style="font-size:11.5px;color:var(--muted);line-height:1.5">
              Vì SoftwareFactory tự host, Google bắt buộc 1 file <code>client_secret_*.json</code> duy nhất (bật 6 API: <em>Gmail, Drive, Docs, Sheets, Slides, Calendar</em>, Redirect URI bên dưới). Chọn file xong hệ thống <strong>tự lưu &amp; bật 1-click ngay</strong> — không cần nhập tay.
            </div>
            <div class="ac-cmd-row" style="margin:0">
              <span class="ac-cmd-code">${esc(serverRedirectUri)}</span>
              <button type="button" class="btn btn-xs" data-copy-text="${esc(serverRedirectUri)}">Copy URI</button>
              <a class="btn btn-xs" href="https://console.cloud.google.com/apis/credentials" target="_blank" rel="noopener">Mở Google Console ↗</a>
            </div>
            ${localRedirectUri && localRedirectUri !== serverRedirectUri ? `
              <div class="ac-cmd-row" style="margin:0">
                <span class="ac-cmd-code">${esc(localRedirectUri)}</span>
                <button type="button" class="btn btn-xs" data-copy-text="${esc(localRedirectUri)}">Copy Local</button>
              </div>
            ` : ''}
            <label class="btn btn-sm btn-primary" style="cursor:pointer;justify-content:center;width:100%;margin-top:2px">
              ${gm.savingApp ? '⏳ Đang lưu OAuth App…' : '📂 Chọn file client_secret_*.json (tự lưu ngay)'}
              <input type="file" id="th-gm-json-file" accept=".json,application/json" style="display:none" ${gm.savingApp ? 'disabled' : ''}>
            </label>
            <details>
              <summary style="font-size:11.5px;color:var(--muted);cursor:pointer">Hoặc dán JSON / nhập thủ công Client ID &amp; Secret</summary>
              <div style="display:flex;flex-direction:column;gap:8px;margin-top:8px">
                <textarea id="th-gm-json-text" class="th-textarea" style="min-height:60px;font-size:11.5px" placeholder='{"web":{"client_id":"...apps.googleusercontent.com","client_secret":"GOCSPX-..."}}'></textarea>
                <div class="ac-form-grid">
                  <div class="ac-field">
                    <label>Google Client ID</label>
                    <input type="text" id="th-gm-client-id" value="${esc((c.config && c.config.env_overrides && c.config.env_overrides.GOOGLE_CLIENT_ID) || '')}" placeholder="1234567890-xxx.apps.googleusercontent.com">
                  </div>
                  <div class="ac-field">
                    <label>Google Client Secret</label>
                    <input type="password" id="th-gm-client-secret" value="${esc((c.config && c.config.env_overrides && c.config.env_overrides.GOOGLE_CLIENT_SECRET) || '')}" placeholder="GOCSPX-...">
                  </div>
                </div>
                <div style="display:flex;justify-content:flex-end">
                  <button type="submit" class="btn btn-xs btn-primary" ${gm.savingApp ? 'disabled' : ''}>
                    ${gm.savingApp ? '⏳ Đang lưu…' : '💾 Lưu OAuth App'}
                  </button>
                </div>
              </div>
            </details>
          </form>
        ` : ''}

        <form id="th-gm-oauth-start-form" style="display:flex;flex-direction:column;gap:9px">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap">
            <span style="font-size:12px;color:var(--muted);line-height:1.45;flex:1;min-width:190px">
              ${oauthAppReady
                ? 'Bấm 1 lần để cấp đủ quyền <strong>Gmail + Drive + Docs + Sheets + Slides + Calendar</strong> và tự tạo <code>rclone.conf</code> trên WD_BLACK.'
                : 'Chọn file <code>client_secret_*.json</code> ở trên để mở khoá nút đăng nhập 1-click.'}
            </span>
            <button type="submit" class="btn btn-sm btn-primary th-btn-google" ${(!oauthAppReady || gm.busy) ? 'disabled' : ''} title="${oauthAppReady ? 'Đăng nhập Google 1-click (Full Google + tự xuất rclone.conf)' : 'Chọn file client_secret_*.json trước'}">
              ${gm.busy ? '⏳ Đang chờ xác thực Google…' : (profiles.length > 0 ? '🔐 + Kết nối Google (1-click)' : '🔐 Đăng nhập Google (1-click)')}
            </button>
          </div>
          <details>
            <summary style="font-size:11.5px;color:var(--muted);cursor:pointer">Tuỳ chọn nâng cao (mức quyền, tên gợi nhớ, phạm vi Project)</summary>
            <div class="ac-form-grid" style="margin-top:8px">
              <div class="ac-field">
                <label>Mức quyền Google OAuth</label>
                <select id="th-gm-scopes-mode">
                  <option value="workspace_full" ${(!gm.scopesMode || gm.scopesMode === 'workspace_full') ? 'selected' : ''}>Full Google — Gmail + Drive + Docs + Sheets + Slides + Calendar (Mặc định)</option>
                  <option value="workspace_readonly" ${gm.scopesMode === 'workspace_readonly' ? 'selected' : ''}>Read-Only Google — Chỉ đọc Gmail + Workspace</option>
                  <option value="full" ${gm.scopesMode === 'full' ? 'selected' : ''}>Chỉ Gmail (Full)</option>
                  <option value="readonly" ${gm.scopesMode === 'readonly' ? 'selected' : ''}>Chỉ Gmail (Read-Only)</option>
                </select>
              </div>
              <div class="ac-field">
                <label>Tên gợi nhớ (tuỳ chọn)</label>
                <input type="text" id="th-gm-label" value="${esc(gm.label || '')}" placeholder="vd: Google Công việc">
              </div>
            </div>
            <div class="ac-form-grid" style="margin-top:8px">
              <div class="ac-field">
                <label>Phạm vi áp dụng</label>
                <select id="th-gm-scope">
                  <option value="global" ${gm.scope !== 'projects' ? 'selected' : ''}>Global — toàn bộ SoftwareFactory</option>
                  <option value="projects" ${gm.scope === 'projects' ? 'selected' : ''}>Riêng theo Project</option>
                </select>
              </div>
              <div class="ac-field">
                <label>Project áp dụng (cách nhau dấu phẩy)</label>
                <input type="text" id="th-gm-projects" value="${esc(gm.projects || '')}" placeholder="onlydict, bottradeforex-clone">
              </div>
            </div>
            <label style="display:flex;align-items:center;gap:7px;font-size:12px;cursor:pointer;margin-top:8px">
              <input type="checkbox" id="th-gm-allow-send" ${gm.allowSend !== false ? 'checked' : ''}>
              <span>Cho phép MCP tự gửi / trả lời / gắn nhãn (<code>GMAIL_ALLOW_SEND=true</code>)</span>
            </label>
            <label style="display:flex;align-items:center;gap:7px;font-size:12px;cursor:pointer;margin-top:6px">
              <input type="checkbox" id="th-gm-default" ${gm.setDefault || profiles.length === 0 ? 'checked' : ''}>
              <span>Đặt làm tài khoản mặc định</span>
            </label>
          </details>
          ${gm.lastAuthUrl ? `
            <div style="font-size:12px;padding:8px 10px;border-radius:8px;background:rgba(210,153,34,0.12);border:1px solid rgba(210,153,34,0.35)">
              Trình duyệt chặn popup? <a href="${esc(gm.lastAuthUrl)}" target="_blank" rel="noopener" style="font-weight:600">Bấm vào đây để mở trang Google OAuth ↗</a>
            </div>
          ` : ''}
        </form>
      </div>
    ` : ''}

    ${showOtpBox ? `
      <div class="th-otp-box">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
          <h4>📱 ${hasUserMtproto ? 'Tài khoản Telegram User (OTP / 2FA)' : 'Bước 1 (chỉ 1 lần): Kết nối tài khoản Telegram (SĐT → OTP)'}</h4>
          ${hasUserMtproto
            ? `<span class="th-profile-pill is-user">✓ User Account sẵn sàng @BotFather</span>`
            : `<span class="th-profile-pill is-bot">Chưa có User Session · chỉ cần OTP 1 lần</span>`}
        </div>
        <div style="font-size:12px;color:var(--muted);line-height:1.5">
          Không cần mở <code>@BotFather</code> hay nhập token tay. Chỉ cần xác thực OTP 1 lần duy nhất (lưu cục bộ trên WD_BLACK, <code>chmod 600</code>) — từ đó SoftwareFactory tự tạo mọi bot, tự cài lệnh và tự kết nối Admin cho bạn.
        </div>
        ${!auth.flowId ? `
          <form id="th-tg-otp-start-form" style="display:flex;flex-direction:column;gap:8px">
            <div class="ac-form-grid">
              <div class="ac-field">
                <label>Số điện thoại Telegram (quốc tế) *</label>
                <input type="text" id="th-otp-phone" value="${esc(auth.phone || '')}" placeholder="+84901234567" required>
              </div>
              <div class="ac-field">
                <label>Profile đích</label>
                <select id="th-otp-profile">
                  <option value="__new_user__" ${!hasUserMtproto ? 'selected' : ''}>+ Tạo profile User mới (giữ nguyên bot cũ)</option>
                  ${mtprotoProfiles.map((p) => `<option value="${esc(p.id)}" ${hasUserMtproto && p.account_type === 'user' && p.is_default ? 'selected' : ''}>${esc(p.label)} (${esc(p.id)})</option>`).join('')}
                </select>
              </div>
            </div>
            <label style="display:flex;align-items:center;gap:7px;font-size:12px;cursor:pointer">
              <input type="checkbox" id="th-otp-allow-write" ${auth.allowWrite !== false ? 'checked' : ''}>
              <span>Bật quyền tự tạo bot qua <code>@BotFather</code> (<code>TELEGRAM_ALLOW_WRITE=true</code>)</span>
            </label>
            ${!factoryBotProf ? `
              <label style="display:flex;align-items:center;gap:7px;font-size:12px;cursor:pointer">
                <input type="checkbox" id="th-otp-autocreate-sf" ${auth.autoCreateAfterOtp !== false ? 'checked' : ''}>
                <span><strong>Tự động tạo &amp; bật luôn SoftwareFactory Agent Bot</strong> ngay sau khi xác nhận OTP</span>
              </label>
            ` : ''}
            <div style="display:flex;justify-content:flex-end;gap:8px">
              <button type="submit" class="btn btn-xs btn-primary" ${auth.busy ? 'disabled' : ''}>${auth.busy ? '⏳ Đang gửi OTP…' : '📲 Gửi mã OTP'}</button>
            </div>
          </form>
        ` : `
          <form id="th-tg-otp-verify-form" style="display:flex;flex-direction:column;gap:8px">
            <div style="font-size:12px;color:${auth.codeExpired ? 'var(--yellow)' : 'var(--accent)'}">
              ${auth.codeExpired
                ? `⚠️ Mã OTP trước đó đã hết hạn cho <strong>${esc(auth.phone)}</strong>. Bấm <strong>🔄 Gửi lại mã OTP</strong> ngay bên dưới.`
                : `Đã gửi mã OTP tới app Telegram của <strong>${esc(auth.phone)}</strong>${auth.needs2fa ? ' · Tài khoản bật 2FA, hãy nhập Cloud Password.' : '.'}`}
            </div>
            <div class="ac-form-grid">
              <div class="ac-field">
                <label>Mã OTP từ Telegram ${auth.needs2fa ? '(đã xác nhận)' : '*'}</label>
                <input type="text" id="th-otp-code" placeholder="12345" autocomplete="one-time-code" ${auth.needs2fa ? '' : 'required'}>
              </div>
              <div class="ac-field">
                <label>Mật khẩu 2FA ${auth.needs2fa ? '(Bắt buộc' + (auth.hint ? ' · Gợi ý: ' + esc(auth.hint) : '') + ')' : '(nếu tài khoản bật 2FA)'}</label>
                <input type="password" id="th-otp-pass" placeholder="Cloud password (tuỳ chọn)" ${auth.needs2fa ? 'required' : ''}>
              </div>
            </div>
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
              <div style="display:flex;gap:6px;align-items:center">
                <button type="button" class="btn btn-xs" id="th-otp-reset" ${auth.busy || auth.resending ? 'disabled' : ''}>← Đổi SĐT</button>
                <button type="button" class="btn btn-xs ${auth.codeExpired ? 'btn-primary' : ''}" id="th-otp-resend" ${auth.busy || auth.resending ? 'disabled' : ''}>${auth.resending ? '⏳ Đang gửi lại…' : '🔄 Gửi lại mã OTP'}</button>
              </div>
              <button type="submit" class="btn btn-xs btn-primary" ${auth.busy || auth.resending ? 'disabled' : ''}>${auth.busy ? '⏳ Đang xác thực…' : (auth.autoCreateAfterOtp && !factoryBotProf ? '✓ Xác nhận OTP & Tự tạo Bot luôn' : '✓ Xác nhận đăng nhập')}</button>
            </div>
          </form>
        `}
      </div>
    ` : ''}

    ${(isMtproto || isBotConn) && hasUserMtproto ? `
      <div class="th-otp-box" style="margin-top:8px">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
          <h4>🤖 Tự động tạo Bot qua @BotFather (0 cần điền tay)</h4>
          <div style="display:flex;gap:6px;align-items:center">
            ${factoryBotProf ? `<span class="th-profile-pill is-user">✓ ${esc(factoryBotProf.identity || factoryBotProf.label)}</span>` : ''}
            <button type="button" class="btn btn-xs" id="th-tg-agent-test-notify" ${state.tgAgent.busy ? 'disabled' : ''}>🔔 Test Notify</button>
          </div>
        </div>
        <div style="font-size:12px;color:var(--muted);line-height:1.5">
          Bấm 1 nút bên dưới: tự gọi <code>@BotFather /newbot</code> (tự đổi hậu tố nếu trùng username), cài 14 lệnh, tự gửi <code>/start</code> từ tài khoản Admin và bật <strong>SoftwareFactory Agent</strong> ngay.
        </div>
        <form id="th-tg-create-bot-form" style="display:flex;flex-direction:column;gap:8px">
          <details>
            <summary style="font-size:12px;color:var(--muted);cursor:pointer">Tuỳ chỉnh tên / username bot (không bắt buộc — mặc định tự đặt)</summary>
            <div class="ac-form-grid" style="margin-top:8px">
              <div class="ac-field">
                <label>Tên Bot</label>
                <input type="text" id="th-bf-name" value="${esc(botC.name)}" placeholder="SoftwareFactory Agent">
              </div>
              <div class="ac-field">
                <label>Username đề xuất (kết thúc bằng bot)</label>
                <input type="text" id="th-bf-username" value="${esc(botC.username)}" placeholder="sf_factory_agent_bot">
              </div>
            </div>
            <label style="display:flex;align-items:center;gap:7px;font-size:12px;cursor:pointer;margin-top:6px">
              <input type="checkbox" id="th-bf-bootstrap" ${botC.bootstrapFactory ? 'checked' : ''}>
              <span>Gắn làm <strong>SoftwareFactory Agent</strong> (nhận thông báo &amp; giao nhiệm vụ Control Plane cho Admin)</span>
            </label>
          </details>
          <div style="display:flex;justify-content:flex-end;gap:8px">
            <button type="submit" class="btn btn-xs btn-primary" ${botC.busy ? 'disabled' : ''}>${botC.busy ? '⏳ Đang tự tạo qua @BotFather…' : '🚀 Tự động tạo & bật SoftwareFactory Agent'}</button>
          </div>
        </form>
      </div>
    ` : ''}

    ${editing ? `
      <form id="th-profile-form" class="th-section-box" style="display:flex;flex-direction:column;gap:10px;border-color:var(--accent)">
        <div style="display:flex;justify-content:space-between;align-items:center">
          <h4 style="margin:0">${state.editingProfileId === '__new__' ? `+ Thêm ${esc(unitName)} mới` : `Chỉnh sửa: ${esc(editing.label)}`}</h4>
          <button type="button" class="btn btn-xs" id="th-prof-cancel">✕ Huỷ</button>
        </div>
        <div class="ac-form-grid">
          <div class="ac-field">
            <label>Tên hiển thị *</label>
            <input type="text" id="thp-label" value="${esc(editing.label || '')}" required placeholder="${isBotConn ? 'vd: FeedControlBot, OnlyDict Alert' : 'vd: Main Account, Work Account'}">
          </div>
          <div class="ac-field">
            <label>ID profile (slug, tự tạo nếu để trống)</label>
            <input type="text" id="thp-id" value="${esc(editing.id || '')}" ${state.editingProfileId !== '__new__' ? 'readonly' : ''} placeholder="feedcontrolbot">
          </div>
        </div>
        <div class="ac-form-grid">
          <div class="ac-field">
            <label>Phạm vi</label>
            <select id="thp-scope">
              <option value="global" ${editing.scope !== 'projects' ? 'selected' : ''}>Global — toàn bộ SoftwareFactory</option>
              <option value="projects" ${editing.scope === 'projects' ? 'selected' : ''}>Riêng theo Project</option>
            </select>
          </div>
          <div class="ac-field">
            <label>Project áp dụng (cách nhau dấu phẩy)</label>
            <input type="text" id="thp-projects" value="${esc((editing.projects || []).join(', '))}" placeholder="feedcontrolbot, tg-bots">
          </div>
        </div>
        <div class="ac-field">
          <label>Biến môi trường / Token của profile này (secret tự ẩn bằng <code>••••••••</code>)</label>
          <div class="th-kv-list" id="thp-env-list">
            ${(editEnvEntries.length ? editEnvEntries : [['', '']]).map(([k, v]) => `
              <div class="th-kv-row">
                <input type="text" class="thp-env-k" value="${esc(k)}" placeholder="ENV_KEY">
                <input type="text" class="thp-env-v" value="${esc(v)}" placeholder="value or token">
                <button type="button" class="btn btn-xs th-rm-row">✕</button>
              </div>
            `).join('')}
          </div>
          <button type="button" class="btn btn-xs" id="thp-add-env" style="margin-top:6px">+ Thêm biến</button>
        </div>
        <div class="ac-field">
          <label>Ghi chú</label>
          <input type="text" id="thp-notes" value="${esc(editing.notes || '')}" placeholder="Mô tả vai trò của tài khoản / bot này">
        </div>
        <label style="display:flex;align-items:center;gap:7px;font-size:12px;cursor:pointer">
          <input type="checkbox" id="thp-default" ${editing.is_default || profiles.length === 0 ? 'checked' : ''}>
          <span>Đặt làm profile mặc định cho ${esc(c.name)}</span>
        </label>
        <div style="display:flex;justify-content:flex-end;gap:8px">
          <button type="submit" class="btn btn-xs btn-primary">💾 Lưu Profile</button>
        </div>
      </form>
    ` : ''}

    ${(isGmail && profiles.length > 0) ? '' : profilesListHtml}
  `;
}

function renderDockerRuntimeSection() {
  const dk = state.docker.status;
  const busy = state.docker.busy;
  if (!dk) {
    return `
      <div class="th-section-box" id="th-docker-runtime-box">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
          <h4 style="margin:0">🐳 Docker Desktop Runtime &amp; Quyền Dự Án</h4>
          <button type="button" class="btn btn-xs" id="th-dk-refresh-btn">↻ Quét ngay</button>
        </div>
        <div style="font-size:12px;color:var(--muted);margin-top:8px">Đang tải trạng thái Docker Desktop…</div>
      </div>
    `;
  }

  const st = dk.state || 'stopped';
  const isRunning = st === 'running' || st === 'starting';
  const badgeColor = st === 'running' ? 'var(--green)' : st === 'starting' ? 'var(--yellow)' : 'var(--muted)';
  const badgeText = st === 'running'
    ? `Running${dk.server_version ? ' · v' + dk.server_version : ''}`
    : st === 'starting'
      ? 'Đang khởi động…'
      : st === 'not_installed'
        ? 'Chưa cài đặt'
        : 'Stopped';
  const stor = dk.storage || {};
  const pol = dk.policy || {};
  const containers = dk.containers || [];
  const projects = dk.projects || [];
  const leases = dk.active_leases || [];

  return `
    <div class="th-section-box" id="th-docker-runtime-box" style="display:flex;flex-direction:column;gap:12px">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <h4 style="margin:0">🐳 Docker Desktop Runtime</h4>
          <span class="tag" style="color:${badgeColor};border-color:${badgeColor}">${esc(badgeText)}</span>
          ${pol.factory_full_access ? '<span class="tag" style="color:var(--green);border-color:var(--green)">🔓 Toàn quyền SF</span>' : ''}
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          <button type="button" class="btn btn-xs btn-primary" id="th-dk-start-btn" ${busy || st === 'running' || !dk.installed ? 'disabled' : ''}>
            ${busy && state.docker.action === 'start' ? '⏳ Đang bật…' : '▶ Khởi động'}
          </button>
          <button type="button" class="btn btn-xs" id="th-dk-stop-btn" ${busy || !isRunning ? 'disabled' : ''}>
            ${busy && state.docker.action === 'stop' ? '⏳ Đang tắt…' : '⏹ Tắt Docker'}
          </button>
          <button type="button" class="btn btn-xs" id="th-dk-refresh-btn" ${busy ? 'disabled' : ''}>↻</button>
        </div>
      </div>

      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px;font-size:11.5px">
        <div style="padding:8px 10px;border:1px solid var(--border);border-radius:6px;background:var(--bg)">
          <div style="color:var(--muted)">Containers</div>
          <strong class="mono">${dk.containers_running || 0} đang chạy / ${dk.containers_total || 0} tổng</strong>
        </div>
        <div style="padding:8px 10px;border:1px solid var(--border);border-radius:6px;background:var(--bg)">
          <div style="color:var(--muted)">RAM Docker</div>
          <strong class="mono">${dk.mem_mb || 0} MB (${dk.procs_count || 0} proc)</strong>
        </div>
        <div style="padding:8px 10px;border:1px solid var(--border);border-radius:6px;background:var(--bg)">
          <div style="color:var(--muted)">WD_BLACK Guard</div>
          <strong style="color:${stor.safe_to_start ? 'var(--green)' : 'var(--red)'}">
            ${stor.safe_to_start ? '✓ Mounted' : '✕ Chưa sẵn sàng'}
          </strong>
        </div>
      </div>

      <div style="font-size:11.5px;color:var(--muted);line-height:1.5">
        Daemon ${dk.daemon_ready ? 'sẵn sàng' : 'chưa sẵn sàng'} · Socket Desktop ${dk.desktop_socket_present == null ? 'chưa kiểm tra' : dk.desktop_socket_present ? 'tồn tại' : 'chưa thấy'} · CLI Mission dùng Docker Manager, không mở socket trực tiếp.<br>
        VM Disk: <code class="mono">${esc(stor.data_folder_setting || stor.docker_data_dir || '/Volumes/WD_BLACK/DockerData')}</code>
        ${stor.docker_raw_size_gb != null ? ` · Docker.raw ${esc(stor.docker_raw_size_gb)} GB` : ''}
        ${dk.uptime_seconds > 0 ? ` · Uptime ${esc(dk.uptime_human)}` : ''}
        ${leases.length ? ` · <strong style="color:var(--yellow)">${leases.length} Factory lease đang giữ</strong>` : ''}
      </div>

      ${containers.length ? `
        <div style="border-top:1px solid var(--border);padding-top:8px">
          <div style="font-size:11.5px;color:var(--muted);margin-bottom:5px">Containers (${containers.length}):</div>
          <div style="display:flex;flex-direction:column;gap:4px;max-height:140px;overflow:auto">
            ${containers.map((ct) => `
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;font-size:11.5px;padding:4px 8px;border:1px solid var(--border);border-radius:5px;background:var(--bg)">
                <span class="mono" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap"><strong>${esc(ct.name || ct.id)}</strong> <span style="color:var(--muted)">${esc(ct.image)}</span></span>
                <span class="tag" style="color:${ct.running ? 'var(--green)' : 'var(--muted)'};flex-shrink:0">${esc(ct.state || ct.status)}</span>
              </div>
            `).join('')}
          </div>
        </div>
      ` : ''}

      <form id="th-dk-policy-form" style="border-top:1px solid var(--border);padding-top:10px;display:flex;flex-direction:column;gap:8px;font-size:12px">
        <div style="font-weight:600;color:var(--text)">Quyền Toàn Cục &amp; Chính Sách Tự Bật / Tự Tắt (24GB RAM)</div>
        <label style="display:flex;align-items:flex-start;gap:7px;cursor:pointer;padding:8px 10px;border:1px solid ${pol.factory_full_access ? 'var(--green)' : 'var(--border)'};border-radius:6px;background:var(--bg)">
          <input type="checkbox" id="th-dk-pol-full-access" ${pol.factory_full_access ? 'checked' : ''} style="margin-top:2px">
          <span>
            <strong>🔓 Cho SoftwareFactory toàn quyền dùng Docker (Global)</strong>
            <div style="font-size:11px;color:var(--muted);margin-top:2px">
              Mọi dự án &amp; Mission (trừ dự án chọn riêng <code>verify_only</code>) được tự bật Docker on-demand và chạy Verify/Backend Docker.
              Vẫn giữ khóa <code>WD_BLACK/DockerData</code> và chặn <code>~/.ssh</code>, <code>~/.aws</code>, secrets trong Seatbelt.
              ${!dk.sandbox_socket_env_unlocked ? '<br><span style="color:var(--yellow)">ℹ Lưu ý P1.3: Socket trực tiếp cho agent Verifier đang khoá mặc định (chỉ mở khi host đặt <code>SF_ALLOW_SANDBOX_DOCKER_SOCKET=1</code>).</span>' : '<br><span style="color:var(--green)">✓ SF_ALLOW_SANDBOX_DOCKER_SOCKET=1 đã bật cho Verifier có quyền agent_allowed.</span>'}
            </div>
          </span>
        </label>
        <label style="display:flex;align-items:center;gap:7px;cursor:pointer">
          <input type="checkbox" id="th-dk-pol-factory" ${pol.auto_stop_factory_started_only !== false ? 'checked' : ''}>
          <span>Tự tắt Docker do SoftwareFactory bật on-demand khi rỗng (0 container)</span>
        </label>
        <label style="display:flex;align-items:center;gap:7px;cursor:pointer">
          <input type="checkbox" id="th-dk-pol-idle" ${pol.auto_stop_idle_enabled ? 'checked' : ''}>
          <span>Tự tắt cả Docker mở thủ công khi rỗng (0 container)</span>
        </label>
        <label style="display:flex;align-items:center;gap:7px;cursor:pointer">
          <input type="checkbox" id="th-dk-pol-wd" ${pol.require_wd_black_mount !== false ? 'checked' : ''}>
          <span>Chặn khởi động Docker nếu <code>/Volumes/WD_BLACK/DockerData</code> chưa mount</span>
        </label>
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
          <label style="display:flex;align-items:center;gap:6px">
            <span style="color:var(--muted)">Tự tắt sau idle (phút):</span>
            <input type="number" id="th-dk-pol-mins" min="5" max="1440" value="${esc(pol.auto_stop_idle_minutes ?? 30)}" class="input-dark" style="width:74px;padding:3px 6px">
          </label>
          <button type="submit" class="btn btn-xs" ${state.docker.savingPolicy ? 'disabled' : ''}>
            ${state.docker.savingPolicy ? '⏳ Đang lưu…' : '💾 Lưu chính sách'}
          </button>
        </div>
      </form>

      <div style="border-top:1px solid var(--border);padding-top:10px">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
          <div style="font-weight:600;font-size:12px">Quyền Docker theo từng Dự Án (${projects.length})</div>
          <span style="font-size:11px;color:var(--muted)">${pol.factory_full_access ? '🔓 Global đang BẬT (kế thừa mặc định)' : 'Mặc định chặn · Opt-in từng dự án'}</span>
        </div>
        <div style="display:flex;flex-direction:column;gap:6px;max-height:220px;overflow:auto">
          ${projects.map((pr) => {
            const dp = pr.docker_policy || { access: 'disabled', auto_start: false, auto_stop_after_run: false };
            const isSaving = state.docker.savingProject === pr.slug;
            return `
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;padding:6px 8px;border:1px solid var(--border);border-radius:6px;background:var(--bg);font-size:11.5px">
                <div style="min-width:120px;flex:1">
                  <strong>${esc(pr.slug)}</strong>
                  ${pr.has_docker_files ? ' <span class="tag" style="color:var(--cyan)">Dockerfile</span>' : ''}
                  <div style="font-size:10.5px;color:var(--muted)">${esc(pr.status)}</div>
                </div>
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                  <select class="input-dark" style="font-size:11px;padding:3px 6px" data-dk-proj-access="${esc(pr.slug)}" ${isSaving ? 'disabled' : ''}>
                    <option value="disabled" ${dp.access === 'disabled' ? 'selected' : ''}>${pol.factory_full_access ? 'default → Toàn quyền (Global)' : 'disabled (Chặn)'}</option>
                    <option value="verify_only" ${dp.access === 'verify_only' ? 'selected' : ''}>verify_only (H1 Verify)</option>
                    <option value="agent_allowed" ${dp.access === 'agent_allowed' ? 'selected' : ''}>agent_allowed (Agent + Verify)</option>
                  </select>
                  <label style="display:flex;align-items:center;gap:4px;font-size:11px;color:var(--muted);cursor:pointer" title="Tự bật Docker Desktop khi dự án chạy">
                    <input type="checkbox" data-dk-proj-autostart="${esc(pr.slug)}" ${dp.auto_start ? 'checked' : ''} ${dp.access === 'disabled' || isSaving ? 'disabled' : ''}>
                    Auto-Start
                  </label>
                </div>
              </div>
            `;
          }).join('') || '<div style="font-size:11.5px;color:var(--muted)">Chưa có dự án đăng ký.</div>'}
        </div>
      </div>
    </div>
  `;
}

function renderDrawerOverview(c, isTesting) {
  const lt = c.last_test;
  const ltState = isTesting ? 'running' : ((lt && lt.status) || 'idle');
  const checks = (lt && lt.checks) || [];
  const mcp = c.mcp;

  return `
    <div style="font-size:13px;line-height:1.55;color:var(--text)">${esc(c.description)}</div>

    ${c.id === 'docker' ? renderDockerRuntimeSection() : ''}

    <section class="ac-test-card">
      <div class="ac-test-top">
        <span class="ac-test-icon ${esc(ltState)}">${ltState === 'pass' ? '✓' : ltState === 'fail' ? '!' : ltState === 'warn' ? '!' : ltState === 'running' ? '⏳' : '▶'}</span>
        <div class="ac-test-copy">
          <div class="ac-test-title">
            ${ltState === 'pass' ? 'Kết nối ổn định' : ltState === 'fail' ? 'Kiểm tra kết nối thất bại' : ltState === 'warn' ? 'Cần xác thực hoặc hoàn tất cấu hình' : ltState === 'running' ? 'Đang kiểm tra kết nối…' : 'Kiểm tra kết nối công cụ'}
          </div>
          <div class="ac-test-desc">
            ${lt && lt.tested_at ? `Lần cuối: ${esc(lt.tested_at)} (${lt.duration_ms ?? 0}ms)` : 'Kiểm tra binary CLI, xác thực auth và phản hồi MCP endpoint.'}
          </div>
        </div>
        <div class="ac-test-actions">
          <button type="button" class="btn btn-xs" id="th-preflight-btn" ${isTesting ? 'disabled' : ''}>Preflight</button>
          <button type="button" class="btn btn-xs btn-primary" id="th-livetest-btn" ${isTesting ? 'disabled' : ''}>${isTesting ? 'Đang test…' : 'Run Test'}</button>
        </div>
      </div>
      ${checks.length ? `
        <div style="border-top:1px solid var(--border);padding:10px 14px;display:flex;flex-direction:column;gap:7px">
          ${checks.map((ch) => `
            <div style="display:flex;gap:8px;font-size:12px;line-height:1.45">
              <span style="color:${ch.level === 'error' ? 'var(--red)' : ch.level === 'warn' ? 'var(--yellow)' : 'var(--green)'};font-weight:700">${ch.level === 'error' ? '✕' : ch.level === 'warn' ? '⚠' : '✓'}</span>
              <div style="min-width:0;flex:1">
                <div>${esc(ch.message)}</div>
                ${ch.hint ? `<div style="font-size:11px;color:var(--muted);margin-top:2px">${esc(ch.hint)}</div>` : ''}
              </div>
            </div>
          `).join('')}
        </div>
      ` : ''}
    </section>

    <div class="th-section-box">
      <h4>Năng lực cung cấp (Capabilities)</h4>
      <div class="th-cap-list">
        ${(c.capabilities || []).map((cap) => `<span class="th-cap-pill">${esc(cap)}</span>`).join('') || '<span class="mono">Chưa khai báo</span>'}
      </div>
      ${(c.plugin_skills && c.plugin_skills.length) ? `
        <div style="margin-top:12px">
          <div style="font-size:11px;color:var(--muted);margin-bottom:6px">Plugin Skills (${c.plugin_skills.length}):</div>
          <div class="th-cap-list">
            ${c.plugin_skills.map((sk) => `<span class="tag">${esc(sk)}</span>`).join('')}
          </div>
        </div>
      ` : ''}
      ${(c.mcp_tools && c.mcp_tools.length) ? `
        <div style="margin-top:12px">
          <div style="font-size:11px;color:var(--muted);margin-bottom:6px">Discovered MCP Tools (${c.mcp_tools.length}):</div>
          <div class="th-cap-list">
            ${c.mcp_tools.map((t) => `<span class="tag tag-muted">${esc(t)}</span>`).join('')}
          </div>
        </div>
      ` : ''}
    </div>

    ${mcp ? `
      <div class="th-section-box">
        <h4>MCP Transport</h4>
        <div class="mono" style="font-size:12px;color:var(--text);word-break:break-all">
          <strong>${esc(mcp.transport)}</strong> · ${esc(mcp.url || `${mcp.command} ${(mcp.args || []).join(' ')}`.trim())}
        </div>
      </div>
    ` : ''}

    ${(c.detected_binaries && c.detected_binaries.length) ? `
      <div class="th-section-box">
        <h4>Detected CLI Binaries</h4>
        ${c.detected_binaries.map((b) => `<div class="mono" style="margin-bottom:4px"><strong>${esc(b.name)}</strong> → ${esc(b.path)}</div>`).join('')}
      </div>
    ` : ''}

    ${(c.auth_note || c.install_cmd || c.login_cmd || c.docs_url) ? `
      <div class="th-section-box">
        <h4>${(c.install_cmd || c.login_cmd) ? 'Thiết lập & Xác thực (WD_BLACK)' : 'Hướng dẫn xác thực'}</h4>
        ${c.auth_note ? `
          <div style="font-size:12.5px;color:var(--text);line-height:1.5;margin-bottom:${(c.install_cmd || c.login_cmd || c.docs_url) ? '10px' : '0'}">
            ${esc(c.auth_note)}
          </div>
        ` : ''}
        ${c.install_cmd ? `
          <div style="font-size:11.5px;color:var(--muted);margin-bottom:4px">Cài đặt CLI:</div>
          <div class="ac-cmd-row" style="margin-top:0;margin-bottom:10px">
            <span class="ac-cmd-code">${esc(c.install_cmd)}</span>
            <button type="button" class="btn btn-xs" data-copy-text="${esc(c.install_cmd)}">Copy</button>
          </div>
        ` : ''}
        ${c.login_cmd ? `
          <div style="font-size:11.5px;color:var(--muted);margin-bottom:4px">Lệnh đăng nhập trên Terminal:</div>
          <div class="ac-cmd-row" style="margin-top:0;margin-bottom:8px">
            <span class="ac-cmd-code">${esc(c.login_cmd)}</span>
            <button type="button" class="btn btn-xs" data-copy-text="${esc(c.login_cmd)}">Copy</button>
          </div>
        ` : ''}
        ${c.id === 'google_workspace' ? `
          <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px">
            <button type="button" class="btn btn-xs btn-primary" id="th-open-shared-google-oauth">🔐 Kết nối Google (1-click)</button>
          </div>
        ` : ''}
        ${c.id === 'google_drive' ? `
          <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px">
            <button type="button" class="btn btn-xs btn-primary" id="th-open-shared-google-oauth">🔐 Kết nối Google (1-click)</button>
            <button type="button" class="btn btn-xs" id="th-export-rclone-btn" title="Thường đã tự xuất ngay sau khi đăng nhập Google OAuth">↻ Xuất lại rclone.conf</button>
          </div>
        ` : ''}
        ${c.docs_url ? `<a href="${esc(c.docs_url)}" target="_blank" rel="noopener" style="font-size:12px">📖 Xem tài liệu chính thức ↗</a>` : ''}
      </div>
    ` : ''}
  `;
}

function renderDrawerConfig(c, targetAgents) {
  const cfg = c.config || {};
  const mcp = c.mcp || { transport: 'streamable-http', url: '', command: '', args: [] };
  const envMap = { ...(cfg.env_overrides || {}) };
  for (const k of (c.env_keys || [])) {
    if (!(k in envMap)) envMap[k] = '';
  }
  const envEntries = Object.entries(envMap);
  const headerEntries = Object.entries(cfg.headers || {});
  const boundSet = new Set(cfg.bound_adapters || targetAgents.map((a) => a.id));
  const showMcp = c.kind === 'mcp' || c.kind === 'hybrid' || Boolean(c.mcp);

  return `
    <form id="th-config-form" style="display:flex;flex-direction:column;gap:14px">
      ${showMcp ? `
        <div class="th-section-box">
          <h4>MCP Server Endpoint</h4>
          <div class="ac-field" style="margin-bottom:10px">
            <label>Transport</label>
            <select id="th-cfg-transport">
              <option value="streamable-http" ${mcp.transport === 'streamable-http' ? 'selected' : ''}>Streamable HTTP (Remote MCP)</option>
              <option value="sse" ${mcp.transport === 'sse' ? 'selected' : ''}>SSE (Server-Sent Events)</option>
              <option value="stdio" ${mcp.transport === 'stdio' ? 'selected' : ''}>Stdio (Local Process)</option>
            </select>
          </div>
          <div id="th-mcp-http-fields" style="${mcp.transport === 'stdio' ? 'display:none' : ''}">
            <div class="ac-field" style="margin-bottom:10px">
              <label>MCP Server URL</label>
              <input type="text" id="th-cfg-url" value="${esc(mcp.url || '')}" placeholder="https://mcp.cloudflare.com/mcp">
            </div>
            <div class="ac-field">
              <label>HTTP Headers (vd: Authorization: Bearer ... — token tự ẩn)</label>
              <div class="th-kv-list" id="th-headers-list">
                ${(headerEntries.length ? headerEntries : [['', '']]).map(([k, v]) => `
                  <div class="th-kv-row">
                    <input type="text" class="th-hdr-k" value="${esc(k)}" placeholder="Authorization">
                    <input type="text" class="th-hdr-v" value="${esc(v)}" placeholder="Bearer ...">
                    <button type="button" class="btn btn-xs th-rm-row">✕</button>
                  </div>
                `).join('')}
              </div>
              <button type="button" class="btn btn-xs" id="th-add-hdr" style="margin-top:6px">+ Thêm Header</button>
            </div>
          </div>
          <div id="th-mcp-stdio-fields" style="${mcp.transport === 'stdio' ? '' : 'display:none'}">
            <div class="ac-form-grid">
              <div class="ac-field">
                <label>Command</label>
                <input type="text" id="th-cfg-cmd" value="${esc(mcp.command || '')}" placeholder="npx">
              </div>
              <div class="ac-field">
                <label>Arguments</label>
                <input type="text" id="th-cfg-args" value="${esc((mcp.args || []).join(' '))}" placeholder="-y @playwright/mcp@latest">
              </div>
            </div>
          </div>
        </div>
      ` : ''}

      <div class="th-section-box">
        <h4>API Keys &amp; Environment Variables</h4>
        <div style="font-size:11.5px;color:var(--muted);margin-bottom:10px">
          Lưu cục bộ trên WD_BLACK (<code>chmod 600</code>, không bao giờ push git). Giá trị secret được che bằng <code>••••••••</code>.
        </div>
        <div class="th-kv-list" id="th-env-list">
          ${(envEntries.length ? envEntries : [['', '']]).map(([k, v]) => `
            <div class="th-kv-row">
              <input type="text" class="th-env-k" value="${esc(k)}" placeholder="ENV_VAR_NAME">
              <input type="text" class="th-env-v" value="${esc(v)}" placeholder="value or token">
              <button type="button" class="btn btn-xs th-rm-row">✕</button>
            </div>
          `).join('')}
        </div>
        <button type="button" class="btn btn-xs" id="th-add-env" style="margin-top:6px">+ Thêm biến môi trường</button>
      </div>

      ${(c.kind === 'cli_tool' || c.kind === 'hybrid') ? `
        <div class="th-section-box">
          <h4>CLI Binary Override (tuỳ chọn)</h4>
          <div class="ac-field">
            <input type="text" id="th-cfg-binary" value="${esc(cfg.binary_override || '')}" placeholder="${esc(c.binary_path || '/opt/homebrew/bin/...')}">
          </div>
        </div>
      ` : ''}

      <div class="th-section-box">
        <h4>Phạm vi &amp; AI CLI được cấp quyền (Inject Env)</h4>
        <div class="ac-field" style="margin-bottom:10px">
          <label>Phạm vi áp dụng</label>
          <select id="th-cfg-scope">
            <option value="global" ${cfg.scope !== 'projects' ? 'selected' : ''}>Global — Toàn bộ SoftwareFactory</option>
            <option value="projects" ${cfg.scope === 'projects' ? 'selected' : ''}>Chỉ định theo Project</option>
          </select>
        </div>
        <div class="ac-field" id="th-scope-projects-wrap" style="margin-bottom:10px;${cfg.scope === 'projects' ? '' : 'display:none'}">
          <label>Danh sách tên project (cách nhau bằng dấu phẩy)</label>
          <input type="text" id="th-cfg-projects" value="${esc((cfg.projects || []).join(', '))}" placeholder="onlydict, feedcontrolbot">
        </div>
        <div class="th-checkbox-grid">
          ${targetAgents.map((ag) => `
            <label class="th-check-pill">
              <input type="checkbox" class="th-bound-cb" value="${esc(ag.id)}" ${boundSet.has(ag.id) ? 'checked' : ''}>
              <span>${esc(ag.label)}</span>
            </label>
          `).join('')}
        </div>
        <div class="ac-field" style="margin-top:10px">
          <label>Ghi chú vận hành</label>
          <input type="text" id="th-cfg-notes" value="${esc(cfg.notes || '')}" placeholder="Vd: Dùng account paduc.work@gmail.com cho backup & Workers">
        </div>
      </div>

      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;padding-top:4px">
        ${c.is_custom
          ? `<button type="button" class="btn btn-sm" id="th-delete-btn" style="color:var(--red);border-color:rgba(248,81,73,.4)">🗑 Xoá Connector</button>`
          : '<span></span>'}
        <button type="submit" class="btn btn-sm btn-primary">💾 Lưu cấu hình</button>
      </div>
    </form>
  `;
}

function renderDrawerSync(c, targetAgents) {
  const mcp = c.mcp;
  const snippets = c.snippets || {};

  return `
    <div style="font-size:12.5px;color:var(--muted);line-height:1.5">
      Đồng bộ trực tiếp MCP server này vào file cấu hình của từng AI CLI trên máy (tự tạo bản sao lưu <code>.sf-bak</code> trước khi ghi).
    </div>

    <div class="th-section-box">
      <h4>Trạng thái gắn trên từng AI CLI</h4>
      ${targetAgents.map((ag) => {
        const b = (c.agent_bindings && c.agent_bindings[ag.id]) || { installed: false };
        const busy = state.syncingKey === `${c.id}:${ag.id}`;
        return `
          <div class="th-sync-row">
            <div class="th-sync-info">
              <div class="th-sync-name">
                <span class="th-status-dot ${b.installed ? 'th-status-connected' : 'th-status-available'}"></span>
                <span>${esc(ag.label)}</span>
                ${b.installed ? `<span class="th-bound-chip">${esc(b.via || 'bound')}</span>` : ''}
              </div>
              <div class="th-sync-path" title="${esc(ag.config_path)}">${esc(ag.config_path)}</div>
            </div>
            <div style="display:flex;gap:6px;flex-shrink:0">
              ${mcp ? `
                ${b.installed
                  ? `<button type="button" class="btn btn-xs" data-sync-agent="${esc(ag.id)}" data-sync-action="remove" ${busy ? 'disabled' : ''}>Gỡ</button>`
                  : ''}
                <button type="button" class="btn btn-xs btn-primary" data-sync-agent="${esc(ag.id)}" data-sync-action="add" ${busy ? 'disabled' : ''}>
                  ${busy ? '⏳' : (b.installed ? 'Cập nhật' : 'Sync ngay')}
                </button>
              ` : `<span class="mono" style="font-size:11px">CLI/Plugin</span>`}
            </div>
          </div>
        `;
      }).join('')}
    </div>

    ${mcp ? `
      <div class="th-section-box">
        <h4>Config Snippet (Copy thủ công nếu cần)</h4>
        ${[
          { id: 'agy_local', label: 'Antigravity / Gemini / Cursor (JSON)' },
          { id: 'codex_local', label: 'OpenAI Codex (~/.codex/config.toml)' },
          { id: 'claude_local', label: 'Claude Code CLI' },
        ].map((item) => {
          const code = snippets[item.id] || '';
          if (!code) return '';
          return `
            <div style="margin-bottom:12px">
              <div style="display:flex;justify-content:space-between;align-items:center">
                <span style="font-size:11.5px;font-weight:600;color:var(--text)">${esc(item.label)}</span>
                <button type="button" class="btn btn-xs" data-copy-text="${esc(code)}">Copy</button>
              </div>
              <pre class="th-snippet">${esc(code)}</pre>
            </div>
          `;
        }).join('')}
      </div>
    ` : `
      <div class="th-section-box">
        <h4>Cách Agent sử dụng công cụ này</h4>
        <div style="font-size:12.5px;color:var(--muted);line-height:1.55">
          Connector này hoạt động dưới dạng <strong>CLI / Plugin</strong>. Khi bạn bật công cụ và cấu hình biến môi trường ở tab <em>Cấu hình &amp; Auth</em>, SoftwareFactory sẽ tự động inject env vào các AI CLI chạy trong Dashboard và liệt kê năng lực này vào context của Agent Chat.
        </div>
      </div>
    `}
  `;
}

// ── Add Custom MCP / Tool / Import JSON Modal ────────────────────────────

function renderAddModalHtml() {
  const catOpts = ((state.data && state.data.categories) || [])
    .filter((c) => c.id !== 'all')
    .map((c) => `<option value="${esc(c.id)}" ${c.id === 'custom' ? 'selected' : ''}>${esc(c.label)}</option>`)
    .join('');

  return `
    <div class="modal-overlay show" id="th-add-modal">
      <div class="modal" style="width:580px">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px">
          <h3 style="margin:0">🔌 Kết nối Công cụ / MCP mới</h3>
          <button type="button" class="btn btn-xs" id="th-modal-close">✕</button>
        </div>

        <div class="th-modal-tabs">
          <button type="button" class="btn btn-xs ${state.modalTab === 'mcp' ? 'btn-primary' : ''}" data-mtab="mcp">MCP Server</button>
          <button type="button" class="btn btn-xs ${state.modalTab === 'cli' ? 'btn-primary' : ''}" data-mtab="cli">CLI / API Driver</button>
          <button type="button" class="btn btn-xs ${state.modalTab === 'import' ? 'btn-primary' : ''}" data-mtab="import">{ } Import MCP JSON</button>
        </div>

        ${state.modalTab === 'mcp' ? `
          <form id="th-new-mcp-form">
            <div class="ac-form-grid">
              <div class="form-group"><label>Tên hiển thị *</label><input id="thm-name" required placeholder="vd: Stripe MCP, Sentry, n8n..."></div>
              <div class="form-group"><label>Danh mục</label><select id="thm-cat">${catOpts}</select></div>
            </div>
            <div class="form-group">
              <label>Transport</label>
              <select id="thm-transport">
                <option value="streamable-http">Streamable HTTP (Remote URL)</option>
                <option value="sse">SSE (Server-Sent Events URL)</option>
                <option value="stdio">Stdio (Local command: npx / uvx / python)</option>
              </select>
            </div>
            <div id="thm-url-wrap" class="form-group">
              <label>MCP Server URL *</label>
              <input id="thm-url" placeholder="https://mcp.example.com/mcp">
            </div>
            <div id="thm-stdio-wrap" style="display:none">
              <div class="ac-form-grid">
                <div class="form-group"><label>Command *</label><input id="thm-cmd" placeholder="npx"></div>
                <div class="form-group"><label>Args</label><input id="thm-args" placeholder="-y @vendor/mcp-server"></div>
              </div>
            </div>
            <div class="form-group"><label>Env Keys (cách nhau dấu phẩy, tuỳ chọn)</label><input id="thm-envkeys" placeholder="API_KEY, ACCOUNT_ID"></div>
            <div class="form-group"><label>Mô tả ngắn</label><input id="thm-desc" placeholder="Công cụ này giúp agent làm gì?"></div>
            <div class="modal-actions">
              <button type="button" class="btn" id="th-modal-cancel">Huỷ</button>
              <button type="submit" class="btn btn-primary">Thêm MCP Server</button>
            </div>
          </form>
        ` : ''}

        ${state.modalTab === 'cli' ? `
          <form id="th-new-cli-form">
            <div class="ac-form-grid">
              <div class="form-group"><label>Tên công cụ / Driver *</label><input id="thc-name" required placeholder="vd: AWS CLI, Fly.io, FFmpeg..."></div>
              <div class="form-group"><label>Danh mục</label><select id="thc-cat">${catOpts}</select></div>
            </div>
            <div class="ac-form-grid">
              <div class="form-group"><label>Binary CLI (cách nhau dấu phẩy)</label><input id="thc-bins" placeholder="aws, flyctl, rclone"></div>
              <div class="form-group"><label>Env / Token Keys</label><input id="thc-envkeys" placeholder="AWS_PROFILE, FLY_API_TOKEN"></div>
            </div>
            <div class="form-group"><label>Lệnh đăng nhập / Setup (tuỳ chọn)</label><input id="thc-login" placeholder="fly auth login"></div>
            <div class="form-group"><label>Mô tả ngắn</label><input id="thc-desc" placeholder="Mô tả năng lực của công cụ này"></div>
            <div class="modal-actions">
              <button type="button" class="btn" id="th-modal-cancel">Huỷ</button>
              <button type="submit" class="btn btn-primary">Thêm Tool</button>
            </div>
          </form>
        ` : ''}

        ${state.modalTab === 'import' ? `
          <form id="th-import-form">
            <div style="font-size:12px;color:var(--muted);margin-bottom:10px;line-height:1.5">
              Dán trực tiếp JSON chuẩn <code>mcpServers</code> từ Antigravity, Claude Desktop, Cursor hoặc tài liệu MCP:
            </div>
            <textarea id="thi-json" class="th-textarea" placeholder='{
  "mcpServers": {
    "cloudflare": {
      "url": "https://mcp.cloudflare.com/mcp"
    },
    "my-local-mcp": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-memory"]
    }
  }
}'></textarea>
            <div class="modal-actions">
              <button type="button" class="btn" id="th-modal-cancel">Huỷ</button>
              <button type="submit" class="btn btn-primary">Import ngay</button>
            </div>
          </form>
        ` : ''}
      </div>
    </div>
  `;
}

// ── Event Binding & API Actions ──────────────────────────────────────────

function bindMainEvents(root) {
  root.querySelector('#th-rescan-btn')?.addEventListener('click', () => loadToolsPage(true));
  root.querySelector('#th-add-btn')?.addEventListener('click', () => { state.modalOpen = true; state.modalTab = 'mcp'; renderToolsHub(); });
  root.querySelector('#th-import-btn')?.addEventListener('click', () => { state.modalOpen = true; state.modalTab = 'import'; renderToolsHub(); });

  root.querySelectorAll('[data-view]').forEach((btn) => {
    btn.addEventListener('click', () => { state.view = btn.dataset.view; renderToolsHub(); });
  });

  root.querySelectorAll('[data-cat]').forEach((btn) => {
    btn.addEventListener('click', () => { state.category = btn.dataset.cat; renderToolsHub(); });
  });

  root.querySelectorAll('[data-agent-filter]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const aid = btn.dataset.agentFilter;
      state.agentFilter = state.agentFilter === aid ? '' : aid;
      renderToolsHub();
    });
  });
  root.querySelector('#th-clear-agent')?.addEventListener('click', () => { state.agentFilter = ''; renderToolsHub(); });

  const searchEl = root.querySelector('#th-search-input');
  if (searchEl) {
    searchEl.addEventListener('input', (e) => {
      state.search = e.target.value;
      const region = root.querySelector('#th-cards-region');
      if (region && state.data) {
        region.innerHTML = renderCardsRegionHtml(getFilteredConnectors(), state.data.target_agents || []);
        bindCardsRegionEvents(region);
      }
    });
  }

  bindCardsRegionEvents(root.querySelector('#th-cards-region'));

  // Toggle switches inside drawer
  root.querySelectorAll('#th-drawer [data-toggle-id]').forEach((cb) => {
    cb.addEventListener('change', async () => {
      const cid = cb.dataset.toggleId;
      const enabled = cb.checked;
      try {
        const res = await apiJson('/api/tools/config', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ connector_id: cid, enabled }),
        });
        if (res.ok) {
          showToast(enabled ? 'Đã bật connector' : 'Đã tắt connector');
          await loadToolsPage(false);
        } else {
          showToast(res.error || 'Lỗi cập nhật trạng thái', 'var(--red)');
          cb.checked = !enabled;
        }
      } catch (err) {
        cb.checked = !enabled;
        showToast(err?.message || 'Lỗi cập nhật trạng thái', 'var(--red)');
      }
    });
  });

  // Drawer close & tabs
  root.querySelector('#th-drawer-backdrop')?.addEventListener('click', () => { state.selectedId = ''; renderToolsHub(); });
  root.querySelector('#th-drawer-close')?.addEventListener('click', () => { state.selectedId = ''; renderToolsHub(); });
  root.querySelectorAll('[data-dtab]').forEach((tab) => {
    tab.addEventListener('click', () => { state.drawerTab = tab.dataset.dtab; renderToolsHub(); });
  });

  // Drawer overview actions
  root.querySelector('#th-preflight-btn')?.addEventListener('click', () => runConnectorTest(state.selectedId, false));
  root.querySelector('#th-livetest-btn')?.addEventListener('click', () => runConnectorTest(state.selectedId, true));
  root.querySelector('#th-dk-start-btn')?.addEventListener('click', () => runDockerStart());
  root.querySelector('#th-dk-stop-btn')?.addEventListener('click', () => runDockerStop());
  root.querySelector('#th-dk-refresh-btn')?.addEventListener('click', () => loadDockerStatus(true));
  root.querySelector('#th-dk-policy-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    state.docker.savingPolicy = true;
    renderToolsHub();
    try {
      const payload = {
        factory_full_access: Boolean(root.querySelector('#th-dk-pol-full-access')?.checked),
        auto_stop_factory_started_only: Boolean(root.querySelector('#th-dk-pol-factory')?.checked),
        auto_stop_idle_enabled: Boolean(root.querySelector('#th-dk-pol-idle')?.checked),
        require_wd_black_mount: Boolean(root.querySelector('#th-dk-pol-wd')?.checked),
        auto_stop_idle_minutes: Number(root.querySelector('#th-dk-pol-mins')?.value || 30),
      };
      const res = await apiJson('/api/docker/policy', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (res.ok) {
        if (res.status) state.docker.status = res.status;
        showToast('✓ Đã lưu chính sách Docker Desktop', 'var(--green)');
      } else {
        showToast(res.error || 'Lỗi lưu chính sách Docker', 'var(--red)');
      }
    } catch (err) {
      showToast(err?.message || 'Lỗi lưu chính sách Docker', 'var(--red)');
    } finally {
      state.docker.savingPolicy = false;
      renderToolsHub();
    }
  });
  root.querySelectorAll('[data-dk-proj-access]').forEach((sel) => {
    sel.addEventListener('change', () => {
      const slug = sel.dataset.dkProjAccess;
      const access = sel.value;
      const autoCb = root.querySelector(`[data-dk-proj-autostart="${CSS.escape(slug)}"]`);
      const autoStart = access === 'disabled' ? false : (autoCb ? (autoCb.disabled ? true : autoCb.checked) : true);
      saveDockerProjectPermission(slug, { access, auto_start: autoStart });
    });
  });
  root.querySelectorAll('[data-dk-proj-autostart]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const slug = cb.dataset.dkProjAutostart;
      const sel = root.querySelector(`[data-dk-proj-access="${CSS.escape(slug)}"]`);
      const access = sel ? sel.value : 'verify_only';
      saveDockerProjectPermission(slug, { access, auto_start: cb.checked });
    });
  });
  root.querySelectorAll('[data-copy-text]').forEach((btn) => {
    btn.addEventListener('click', () => copyText(btn.dataset.copyText || ''));
  });

  // Multi-Profile tab actions
  root.querySelector('#th-prof-add-btn')?.addEventListener('click', () => {
    state.editingProfileId = '__new__';
    renderToolsHub();
  });
  root.querySelector('#th-prof-cancel')?.addEventListener('click', () => {
    state.editingProfileId = '';
    renderToolsHub();
  });
  root.querySelectorAll('[data-prof-edit]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.editingProfileId = btn.dataset.profEdit;
      renderToolsHub();
    });
  });
  root.querySelectorAll('[data-prof-default]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const pid = btn.dataset.profDefault;
      try {
        const res = await apiJson('/api/tools/profile/default', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ connector_id: state.selectedId, profile_id: pid }),
        });
        if (res.ok) {
          showToast('Đã đổi profile mặc định');
          await loadToolsPage(false);
        } else {
          showToast(res.error || 'Lỗi đặt mặc định', 'var(--red)');
        }
      } catch (err) {
        showToast(err?.message || 'Lỗi đặt mặc định', 'var(--red)');
      }
    });
  });
  root.querySelectorAll('[data-prof-del]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const pid = btn.dataset.profDel;
      if (!confirm(`Xoá profile "${pid}"?`)) return;
      try {
        const res = await apiJson('/api/tools/profile/delete', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ connector_id: state.selectedId, profile_id: pid }),
        });
        if (res.ok) {
          if (state.editingProfileId === pid) state.editingProfileId = '';
          showToast(`Đã xoá profile ${pid}`);
          await loadToolsPage(false);
        } else {
          showToast(res.error || 'Lỗi xoá profile', 'var(--red)');
        }
      } catch (err) {
        showToast(err?.message || 'Lỗi xoá profile', 'var(--red)');
      }
    });
  });
  root.querySelectorAll('[data-prof-test]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const pid = btn.dataset.profTest;
      state.testingProfileKey = `${state.selectedId}:${pid}`;
      renderToolsHub();
      try {
        const res = await apiJson('/api/tools/profile/test', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ connector_id: state.selectedId, profile_id: pid }),
        });
        if (res.ok && res.result) {
          const st = res.result.status;
          showToast(
            res.result.message || (st === 'pass' ? '✓ Profile kết nối tốt' : '⚠ Kiểm tra lại profile'),
            st === 'pass' ? 'var(--green)' : st === 'fail' ? 'var(--red)' : 'var(--yellow)',
          );
          await loadToolsPage(false);
        } else {
          showToast(res.error || 'Test profile lỗi', 'var(--red)');
        }
      } catch (err) {
        showToast(err?.message || 'Test profile lỗi', 'var(--red)');
      } finally {
        state.testingProfileKey = '';
        renderToolsHub();
      }
    });
  });
  root.querySelector('#thp-add-env')?.addEventListener('click', () => {
    const list = root.querySelector('#thp-env-list');
    if (!list) return;
    const row = document.createElement('div');
    row.className = 'th-kv-row';
    row.innerHTML = `<input type="text" class="thp-env-k" placeholder="ENV_KEY"><input type="text" class="thp-env-v" placeholder="value"><button type="button" class="btn btn-xs th-rm-row">✕</button>`;
    row.querySelector('.th-rm-row').addEventListener('click', () => row.remove());
    list.appendChild(row);
  });
  root.querySelector('#th-profile-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const envOverrides = {};
    root.querySelectorAll('#thp-env-list .th-kv-row').forEach((row) => {
      const k = row.querySelector('.thp-env-k')?.value.trim();
      const v = row.querySelector('.thp-env-v')?.value.trim();
      if (k && v) envOverrides[k] = v;
    });
    const payload = {
      connector_id: state.selectedId,
      profile_id: root.querySelector('#thp-id')?.value.trim() || '',
      label: root.querySelector('#thp-label')?.value.trim() || '',
      scope: root.querySelector('#thp-scope')?.value || 'global',
      projects: root.querySelector('#thp-projects')?.value || '',
      notes: root.querySelector('#thp-notes')?.value.trim() || '',
      set_default: Boolean(root.querySelector('#thp-default')?.checked),
      env_overrides: envOverrides,
    };
    try {
      const res = await apiJson('/api/tools/profile/save', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (res.ok) {
        state.editingProfileId = '';
        showToast(`Đã lưu profile "${payload.label}"`);
        await loadToolsPage(false);
      } else {
        showToast(res.error || 'Lỗi lưu profile', 'var(--red)');
      }
    } catch (err) {
      showToast(err?.message || 'Lỗi lưu profile', 'var(--red)');
    }
  });

  // Gmail Multi-Account OAuth2 handlers
  const launchGmailOAuthPopup = async (payload) => {
    const w = 560;
    const h = 700;
    const left = Math.max(0, Math.round(window.screenX + (window.outerWidth - w) / 2));
    const top = Math.max(0, Math.round(window.screenY + (window.outerHeight - h) / 2));
    // Open popup synchronously inside user click gesture so browser popup blockers never block it
    const popup = window.open(
      'about:blank',
      'sf_gmail_oauth',
      `width=${w},height=${h},left=${left},top=${top},noopener=no,resizable=yes,scrollbars=yes`,
    );
    if (popup && !popup.closed) {
      try {
        popup.document.title = 'Đang chuyển tới Google OAuth · SoftwareFactory';
        popup.document.body.innerHTML = '<div style="font-family:-apple-system,sans-serif;padding:32px;text-align:center;color:#e6edf3;background:#0d1117;min-height:100vh;box-sizing:border-box"><h3>🔐 Đang mở Google OAuth2…</h3><p style="color:#8b949e;font-size:13px">Vui lòng chọn tài khoản Gmail muốn kết nối.</p></div>';
      } catch (_) {}
    }

    state.gmailAuth.busy = true;
    state.gmailAuth.lastAuthUrl = '';
    renderToolsHub();
    try {
      const res = await apiJson('/api/tools/gmail/oauth/start', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          ...payload,
          redirect_uri: `${window.location.origin}/api/tools/gmail/oauth/callback`,
        }),
      });
      if (res.ok && res.auth_url) {
        if (popup && !popup.closed) {
          popup.location.href = res.auth_url;
          popup.focus();
          showToast('Đã mở cửa sổ Google OAuth — hãy chọn tài khoản Gmail để cấp quyền');
        } else {
          state.gmailAuth.lastAuthUrl = res.auth_url;
          showToast('Popup bị chặn — bấm vào link Google OAuth màu vàng bên dưới', 'var(--yellow)');
        }
        // Release busy lock after a short grace period so user can retry if they close the popup manually
        setTimeout(() => {
          if (state.gmailAuth.busy) {
            state.gmailAuth.busy = false;
            renderToolsHub();
          }
        }, 4500);
      } else {
        if (popup && !popup.closed) popup.close();
        state.gmailAuth.busy = false;
        showToast(res.error || 'Không khởi tạo được Google OAuth', 'var(--red)');
      }
    } catch (err) {
      if (popup && !popup.closed) popup.close();
      state.gmailAuth.busy = false;
      showToast(err?.message || 'Không khởi tạo được Google OAuth', 'var(--red)');
    } finally {
      renderToolsHub();
    }
  };

  root.querySelector('#th-gm-edit-app-btn')?.addEventListener('click', () => {
    state.gmailAuth.editingApp = true;
    renderToolsHub();
  });
  root.querySelector('#th-gm-cancel-app-btn')?.addEventListener('click', () => {
    state.gmailAuth.editingApp = false;
    renderToolsHub();
  });
  root.querySelector('#th-gm-json-file')?.addEventListener('change', async (e) => {
    const file = e.target.files && e.target.files[0];
    if (!file) return;
    try {
      const txt = await file.text();
      const parsed = JSON.parse(txt);
      const inner = parsed.web || parsed.installed || parsed;
      if (!inner || !inner.client_id || !inner.client_secret) {
        showToast('File JSON thiếu client_id hoặc client_secret', 'var(--red)');
        return;
      }
      state.gmailAuth.savingApp = true;
      renderToolsHub();
      const res = await apiJson('/api/tools/gmail/oauth/app', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ credentials_json: txt }),
      });
      if (res.ok) {
        state.gmailAuth.editingApp = false;
        showToast(`✓ Đã tự lưu ${file.name} — bấm Đăng nhập Google (1-click) để kết nối`, 'var(--green)');
        await loadToolsPage(false);
      } else {
        showToast(res.error || 'Lỗi lưu Google OAuth App', 'var(--red)');
      }
    } catch (_) {
      showToast('File JSON không hợp lệ', 'var(--red)');
    } finally {
      state.gmailAuth.savingApp = false;
      renderToolsHub();
    }
  });
  root.querySelector('#th-gm-app-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const credentialsJson = root.querySelector('#th-gm-json-text')?.value.trim() || '';
    const clientId = root.querySelector('#th-gm-client-id')?.value.trim() || '';
    const clientSecret = root.querySelector('#th-gm-client-secret')?.value.trim() || '';
    state.gmailAuth.savingApp = true;
    renderToolsHub();
    try {
      const res = await apiJson('/api/tools/gmail/oauth/app', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          credentials_json: credentialsJson,
          client_id: clientId,
          client_secret: clientSecret,
        }),
      });
      if (res.ok) {
        state.gmailAuth.editingApp = false;
        showToast(res.message || '✓ Đã lưu Google OAuth App', 'var(--green)');
        await loadToolsPage(false);
      } else {
        showToast(res.error || 'Lỗi lưu Google OAuth App', 'var(--red)');
      }
    } catch (err) {
      showToast(err?.message || 'Lỗi lưu Google OAuth App', 'var(--red)');
    } finally {
      state.gmailAuth.savingApp = false;
      renderToolsHub();
    }
  });
  root.querySelector('#th-gm-oauth-start-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const label = root.querySelector('#th-gm-label')?.value.trim() || '';
    const scopesMode = root.querySelector('#th-gm-scopes-mode')?.value || 'workspace_full';
    const scope = root.querySelector('#th-gm-scope')?.value || 'global';
    const projects = root.querySelector('#th-gm-projects')?.value.trim() || '';
    const isRoMode = scopesMode === 'readonly' || scopesMode === 'workspace_readonly';
    const allowSend = isRoMode ? false : Boolean(root.querySelector('#th-gm-allow-send')?.checked);
    const allowWorkspaceWrite = scopesMode === 'workspace_full';
    const setDefault = Boolean(root.querySelector('#th-gm-default')?.checked);
    state.gmailAuth = {
      ...state.gmailAuth,
      label,
      scopesMode,
      scope,
      projects,
      allowSend,
      allowWorkspaceWrite,
      setDefault,
    };
    await launchGmailOAuthPopup({
      label,
      scopes_mode: scopesMode,
      scope,
      projects,
      allow_send: allowSend,
      allow_workspace_write: allowWorkspaceWrite,
      set_default: setDefault,
    });
  });
  root.querySelector('#th-open-shared-google-oauth')?.addEventListener('click', async () => {
    const all = (state.data && state.data.connectors) || [];
    const gmConn = all.find((x) => x.id === 'gmail_mcp');
    state.selectedId = 'gmail_mcp';
    state.drawerTab = 'profiles';
    state.gmailAuth.scopesMode = 'workspace_full';
    if (gmConn && gmConn.oauth_app_configured) {
      await launchGmailOAuthPopup({
        scopes_mode: 'workspace_full',
        allow_send: true,
        allow_workspace_write: true,
        set_default: !(gmConn.profiles || []).some((p) => p.account_type === 'gmail_oauth'),
      });
    } else {
      renderToolsHub();
    }
  });
  root.querySelector('#th-export-rclone-btn')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    if (btn) btn.disabled = true;
    try {
      const res = await apiJson('/api/tools/google/export-rclone', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ remote_name: 'gdrive' }),
      });
      if (res.ok) {
        showToast(`✓ Đã xuất remote [${res.remote_name}] (${res.email}) sang ${res.config_path}`, 'var(--green)');
        await loadToolsPage(false);
      } else {
        showToast(res.error || 'Chưa thể xuất rclone.conf', 'var(--red)');
      }
    } catch (err) {
      showToast(err?.message || 'Lỗi xuất rclone.conf', 'var(--red)');
    } finally {
      if (btn) btn.disabled = false;
    }
  });
  root.querySelectorAll('[data-gm-reauth]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const pid = btn.dataset.gmReauth || '';
      const hint = btn.dataset.gmHint || '';
      const chosenMode = root.querySelector('#th-gm-scopes-mode')?.value || state.gmailAuth.scopesMode || 'workspace_full';
      const isRo = chosenMode === 'readonly' || chosenMode === 'workspace_readonly';
      await launchGmailOAuthPopup({
        target_profile_id: pid,
        login_hint: hint,
        scopes_mode: chosenMode,
        allow_send: !isRo,
        allow_workspace_write: chosenMode === 'workspace_full',
      });
    });
  });
  root.querySelectorAll('[data-gm-send-toggle]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const pid = btn.dataset.gmSendToggle || '';
      const allowSend = btn.dataset.gmNextSend === '1';
      state.gmailAuth.togglingProfileId = pid;
      renderToolsHub();
      try {
        const res = await apiJson('/api/tools/gmail/profile/send-toggle', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ profile_id: pid, allow_send: allowSend }),
        });
        if (res.ok) {
          showToast(allowSend ? '✓ Đã bật quyền gửi & trả lời mail cho tài khoản này' : '🔒 Đã chuyển tài khoản về chế độ Read-Only', 'var(--green)');
          await loadToolsPage(false);
        } else {
          showToast(res.error || 'Không đổi được quyền gửi mail', 'var(--red)');
        }
      } catch (err) {
        showToast(err?.message || 'Không đổi được quyền gửi mail', 'var(--red)');
      } finally {
        state.gmailAuth.togglingProfileId = '';
        renderToolsHub();
      }
    });
  });
  root.querySelectorAll('[data-gws-write-toggle]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const pid = btn.dataset.gwsWriteToggle || '';
      const allowWrite = btn.dataset.gwsNextWrite === '1';
      state.gmailAuth.togglingProfileId = pid;
      renderToolsHub();
      try {
        const res = await apiJson('/api/tools/google/workspace-write-toggle', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ profile_id: pid, allow_write: allowWrite }),
        });
        if (res.ok) {
          showToast(allowWrite ? '✓ Đã bật quyền ghi Google Workspace' : '🔒 Đã khoá quyền ghi Google Workspace', 'var(--green)');
          await loadToolsPage(false);
        } else {
          showToast(res.error || 'Không đổi được quyền Google Workspace', 'var(--red)');
        }
      } catch (err) {
        showToast(err?.message || 'Không đổi được quyền Google Workspace', 'var(--red)');
      } finally {
        state.gmailAuth.togglingProfileId = '';
        renderToolsHub();
      }
    });
  });

  // Telegram MTProto OTP / 2FA Login Wizard
  const sendOtpRequest = async ({ phone, selPid, allowWrite, autoCreateAfterOtp, isResend = false }) => {
    state.tgAuth = {
      ...state.tgAuth,
      phone,
      needs2fa: false,
      codeExpired: false,
      hint: '',
      busy: !isResend,
      resending: isResend,
      targetProfileId: selPid,
      allowWrite,
      autoCreateAfterOtp,
    };
    renderToolsHub();
    try {
      const isNew = !selPid || selPid === '__new_user__';
      const res = await apiJson('/api/tools/telegram/auth/start', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          phone_number: phone,
          profile_id: isNew ? '' : selPid,
          create_new: isNew,
          label: isNew ? 'Telegram Admin User' : '',
          allow_write: allowWrite,
        }),
      });
      if (res.ok) {
        state.tgAuth = {
          flowId: res.auth_flow_id,
          phone,
          needs2fa: false,
          codeExpired: false,
          hint: '',
          busy: false,
          resending: false,
          targetProfileId: selPid,
          allowWrite,
          autoCreateAfterOtp,
        };
        showToast(isResend ? '✓ Đã gửi mã OTP mới tới Telegram!' : (res.message || 'Đã gửi mã OTP tới Telegram'), 'var(--green)');
      } else {
        showToast(res.error || 'Không gửi được OTP', 'var(--red)');
      }
    } catch (err) {
      showToast(err?.message || 'Không gửi được OTP', 'var(--red)');
    } finally {
      state.tgAuth.busy = false;
      state.tgAuth.resending = false;
      renderToolsHub();
    }
  };

  root.querySelector('#th-tg-otp-start-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const phone = root.querySelector('#th-otp-phone')?.value.trim() || '';
    const selPid = root.querySelector('#th-otp-profile')?.value || '__new_user__';
    const allowWrite = Boolean(root.querySelector('#th-otp-allow-write')?.checked);
    const autoCreateEl = root.querySelector('#th-otp-autocreate-sf');
    const autoCreateAfterOtp = autoCreateEl ? Boolean(autoCreateEl.checked) : false;
    await sendOtpRequest({ phone, selPid, allowWrite, autoCreateAfterOtp, isResend: false });
  });
  root.querySelector('#th-otp-resend')?.addEventListener('click', async () => {
    if (!state.tgAuth.phone) return;
    await sendOtpRequest({
      phone: state.tgAuth.phone,
      selPid: state.tgAuth.targetProfileId || '__new_user__',
      allowWrite: state.tgAuth.allowWrite !== false,
      autoCreateAfterOtp: Boolean(state.tgAuth.autoCreateAfterOtp),
      isResend: true,
    });
  });
  root.querySelector('#th-otp-reset')?.addEventListener('click', () => {
    state.tgAuth = {
      flowId: '',
      phone: state.tgAuth.phone,
      needs2fa: false,
      codeExpired: false,
      hint: '',
      busy: false,
      resending: false,
      targetProfileId: '',
      allowWrite: state.tgAuth.allowWrite,
      autoCreateAfterOtp: state.tgAuth.autoCreateAfterOtp,
    };
    renderToolsHub();
  });
  root.querySelector('#th-tg-otp-verify-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const code = root.querySelector('#th-otp-code')?.value.trim() || '';
    const password = root.querySelector('#th-otp-pass')?.value || '';
    const shouldAutoCreate = Boolean(state.tgAuth.autoCreateAfterOtp && state.tgAuth.allowWrite);
    state.tgAuth.busy = true;
    state.tgAuth.codeExpired = false;
    renderToolsHub();
    try {
      const res = await apiJson('/api/tools/telegram/auth/verify', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          auth_flow_id: state.tgAuth.flowId,
          code,
          password,
          allow_write: state.tgAuth.allowWrite,
        }),
      });
      if (res.ok) {
        state.tgAuth = { flowId: '', phone: '', needs2fa: false, codeExpired: false, hint: '', busy: false, resending: false, targetProfileId: '', allowWrite: true, autoCreateAfterOtp: true };
        showToast(`✓ Đã đăng nhập User Account ${res.identity || ''}!`);
        if (shouldAutoCreate) {
          showToast('🤖 Đang tự động tạo SoftwareFactory Agent Bot qua @BotFather…');
          state.tgBotCreate.busy = true;
          renderToolsHub();
          try {
            const bRes = await apiJson('/api/tools/telegram/bot/create', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ bootstrap_factory_agent: true }),
            });
            if (bRes.ok) {
              state.tgBotCreate.lastResult = bRes;
              showToast(`🎉 Đã tự tạo ${bRes.bot_username} & bật SoftwareFactory Agent!`, 'var(--green)');
            } else {
              showToast(bRes.error || 'Chưa tạo được bot tự động — bạn có thể bấm nút Tự tạo lại bên dưới.', 'var(--yellow)');
            }
          } finally {
            state.tgBotCreate.busy = false;
          }
        }
        await loadToolsPage(false);
      } else if (res.needs_2fa) {
        state.tgAuth.needs2fa = true;
        state.tgAuth.hint = res.hint || '';
        showToast(res.error || 'Nhập mật khẩu 2FA để hoàn tất', 'var(--yellow)');
      } else {
        if (res.code_expired || String(res.error || '').toLowerCase().includes('hết hạn')) {
          state.tgAuth.codeExpired = true;
        }
        showToast(res.error || 'Xác thực OTP thất bại', 'var(--red)');
      }
    } catch (err) {
      const msg = err?.message || 'Xác thực OTP thất bại';
      if (msg.toLowerCase().includes('hết hạn')) state.tgAuth.codeExpired = true;
      showToast(msg, 'var(--red)');
    } finally {
      state.tgAuth.busy = false;
      renderToolsHub();
    }
  });

  // Auto-create Telegram Bot via @BotFather + SoftwareFactory Agent bootstrap
  root.querySelector('#th-tg-create-bot-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const name = root.querySelector('#th-bf-name')?.value.trim() || 'SoftwareFactory Agent';
    const username = root.querySelector('#th-bf-username')?.value.trim() || 'sf_factory_agent_bot';
    const bootstrapFactory = Boolean(root.querySelector('#th-bf-bootstrap')?.checked);
    state.tgBotCreate = { ...state.tgBotCreate, busy: true, name, username, bootstrapFactory };
    renderToolsHub();
    try {
      const res = await apiJson('/api/tools/telegram/bot/create', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name,
          username,
          bootstrap_factory_agent: bootstrapFactory,
        }),
      });
      if (res.ok) {
        state.tgBotCreate.lastResult = res;
        showToast(`✓ Đã tạo bot ${res.bot_username} & kết nối thành công!`, 'var(--green)');
        await loadToolsPage(false);
      } else {
        showToast(res.error || 'Không tạo được bot qua @BotFather', 'var(--red)');
      }
    } catch (err) {
      showToast(err?.message || 'Không tạo được bot qua @BotFather', 'var(--red)');
    } finally {
      state.tgBotCreate.busy = false;
      renderToolsHub();
    }
  });

  root.querySelector('#th-tg-agent-test-notify')?.addEventListener('click', async () => {
    state.tgAgent.busy = true;
    renderToolsHub();
    try {
      const res = await apiJson('/api/telegram-agent/notify', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          text: '🏭 Ping kiểm tra từ SoftwareFactory Dashboard — kênh thông báo & giao nhiệm vụ đang hoạt động bình thường!',
        }),
      });
      if (res.ok) {
        showToast('✓ Đã gửi tin nhắn test tới Admin Telegram', 'var(--green)');
      } else {
        showToast(res.error || 'Chưa gửi được tin nhắn test', 'var(--yellow)');
      }
    } catch (err) {
      showToast(err?.message || 'Lỗi gửi tin nhắn test', 'var(--red)');
    } finally {
      state.tgAgent.busy = false;
      renderToolsHub();
    }
  });

  // Drawer config form
  const trSel = root.querySelector('#th-cfg-transport');
  if (trSel) {
    trSel.addEventListener('change', () => {
      const isStdio = trSel.value === 'stdio';
      const httpEl = root.querySelector('#th-mcp-http-fields');
      const stdioEl = root.querySelector('#th-mcp-stdio-fields');
      if (httpEl) httpEl.style.display = isStdio ? 'none' : '';
      if (stdioEl) stdioEl.style.display = isStdio ? '' : 'none';
    });
  }
  const scopeSel = root.querySelector('#th-cfg-scope');
  if (scopeSel) {
    scopeSel.addEventListener('change', () => {
      const wrap = root.querySelector('#th-scope-projects-wrap');
      if (wrap) wrap.style.display = scopeSel.value === 'projects' ? '' : 'none';
    });
  }

  const wireKvAdd = (btnId, listId, kCls, vCls, kPh, vPh) => {
    root.querySelector(btnId)?.addEventListener('click', () => {
      const list = root.querySelector(listId);
      if (!list) return;
      const row = document.createElement('div');
      row.className = 'th-kv-row';
      row.innerHTML = `<input type="text" class="${kCls}" placeholder="${kPh}"><input type="text" class="${vCls}" placeholder="${vPh}"><button type="button" class="btn btn-xs th-rm-row">✕</button>`;
      row.querySelector('.th-rm-row').addEventListener('click', () => row.remove());
      list.appendChild(row);
    });
  };
  wireKvAdd('#th-add-env', '#th-env-list', 'th-env-k', 'th-env-v', 'ENV_KEY', 'value');
  wireKvAdd('#th-add-hdr', '#th-headers-list', 'th-hdr-k', 'th-hdr-v', 'Header-Name', 'value');
  root.querySelectorAll('.th-rm-row').forEach((b) => b.addEventListener('click', () => b.closest('.th-kv-row')?.remove()));

  root.querySelector('#th-config-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    await saveCurrentDrawerConfig(root);
  });

  root.querySelector('#th-delete-btn')?.addEventListener('click', async () => {
    const c = getSelectedConnector();
    if (!c || !confirm(`Xoá custom connector "${c.name}"?`)) return;
    try {
      const res = await apiJson('/api/tools/delete', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ connector_id: c.id }),
      });
      if (res.ok) {
        showToast(`Đã xoá ${c.name}`);
        state.selectedId = '';
        await loadToolsPage(false);
      } else {
        showToast(res.error || 'Không thể xoá', 'var(--red)');
      }
    } catch (err) {
      showToast(err?.message || 'Không thể xoá', 'var(--red)');
    }
  });

  // Drawer sync actions
  root.querySelectorAll('[data-sync-agent]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const targetAgent = btn.dataset.syncAgent;
      const action = btn.dataset.syncAction || 'add';
      state.syncingKey = `${state.selectedId}:${targetAgent}`;
      renderToolsHub();
      try {
        const res = await apiJson('/api/tools/sync', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ connector_id: state.selectedId, target_agent: targetAgent, action }),
        });
        if (res.ok) {
          showToast(action === 'add' ? `Đã đồng bộ vào ${targetAgent}` : `Đã gỡ khỏi ${targetAgent}`);
          await loadToolsPage(false);
        } else {
          showToast(res.error || 'Lỗi đồng bộ cấu hình', 'var(--red)');
        }
      } catch (err) {
        showToast(err?.message || 'Lỗi đồng bộ cấu hình', 'var(--red)');
      } finally {
        state.syncingKey = '';
        renderToolsHub();
      }
    });
  });

  // Modal events
  const closeModal = () => { state.modalOpen = false; renderToolsHub(); };
  root.querySelector('#th-modal-close')?.addEventListener('click', closeModal);
  root.querySelector('#th-modal-cancel')?.addEventListener('click', closeModal);
  root.querySelector('#th-add-modal')?.addEventListener('click', (e) => {
    if (e.target && e.target.id === 'th-add-modal') closeModal();
  });
  root.querySelectorAll('[data-mtab]').forEach((btn) => {
    btn.addEventListener('click', () => { state.modalTab = btn.dataset.mtab; renderToolsHub(); });
  });

  const mTr = root.querySelector('#thm-transport');
  if (mTr) {
    mTr.addEventListener('change', () => {
      const isStdio = mTr.value === 'stdio';
      const u = root.querySelector('#thm-url-wrap');
      const s = root.querySelector('#thm-stdio-wrap');
      if (u) u.style.display = isStdio ? 'none' : '';
      if (s) s.style.display = isStdio ? '' : 'none';
    });
  }

  root.querySelector('#th-new-mcp-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const transport = root.querySelector('#thm-transport')?.value || 'streamable-http';
    const payload = {
      name: root.querySelector('#thm-name')?.value.trim(),
      kind: 'mcp',
      category: root.querySelector('#thm-cat')?.value || 'custom',
      description: root.querySelector('#thm-desc')?.value.trim(),
      env_keys: root.querySelector('#thm-envkeys')?.value || '',
      mcp: {
        transport,
        url: transport === 'stdio' ? '' : (root.querySelector('#thm-url')?.value.trim() || ''),
        command: transport === 'stdio' ? (root.querySelector('#thm-cmd')?.value.trim() || '') : '',
        args: transport === 'stdio' ? (root.querySelector('#thm-args')?.value.trim() || '') : [],
      },
    };
    try {
      const res = await apiJson('/api/tools/custom', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (res.ok) {
        state.modalOpen = false;
        state.selectedId = res.connector_id;
        state.drawerTab = 'sync';
        showToast(`Đã thêm MCP Server "${payload.name}"`);
        await loadToolsPage(false);
      } else {
        showToast(res.error || 'Không thể thêm MCP', 'var(--red)');
      }
    } catch (err) {
      showToast(err?.message || 'Không thể thêm MCP', 'var(--red)');
    }
  });

  root.querySelector('#th-new-cli-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const payload = {
      name: root.querySelector('#thc-name')?.value.trim(),
      kind: 'cli_tool',
      category: root.querySelector('#thc-cat')?.value || 'custom',
      binaries: root.querySelector('#thc-bins')?.value || '',
      env_keys: root.querySelector('#thc-envkeys')?.value || '',
      login_cmd: root.querySelector('#thc-login')?.value.trim() || '',
      description: root.querySelector('#thc-desc')?.value.trim() || '',
    };
    try {
      const res = await apiJson('/api/tools/custom', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (res.ok) {
        state.modalOpen = false;
        state.selectedId = res.connector_id;
        state.drawerTab = 'config';
        showToast(`Đã thêm Tool "${payload.name}"`);
        await loadToolsPage(false);
      } else {
        showToast(res.error || 'Không thể thêm Tool', 'var(--red)');
      }
    } catch (err) {
      showToast(err?.message || 'Không thể thêm Tool', 'var(--red)');
    }
  });

  root.querySelector('#th-import-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const jsonText = root.querySelector('#thi-json')?.value || '';
    try {
      const res = await apiJson('/api/tools/import-mcp', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ json_text: jsonText }),
      });
      if (res.ok) {
        state.modalOpen = false;
        showToast(`Đã import ${res.count} MCP server thành công`);
        await loadToolsPage(false);
      } else {
        showToast(res.error || 'Import JSON thất bại', 'var(--red)');
      }
    } catch (err) {
      showToast(err?.message || 'Import JSON thất bại', 'var(--red)');
    }
  });
}

async function runConnectorTest(cid, liveProbe) {
  if (!cid) return;
  state.testingId = cid;
  if (!state.selectedId) {
    state.selectedId = cid;
    state.drawerTab = 'overview';
  }
  renderToolsHub();
  try {
    const res = await apiJson('/api/tools/test', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ connector_id: cid, live_probe: liveProbe }),
    });
    if (res.ok && res.result) {
      const st = res.result.status;
      showToast(
        st === 'pass' ? '✓ Kết nối thành công' : st === 'warn' ? '⚠ Kết nối cần chú ý / xác thực' : '✕ Kết nối thất bại',
        st === 'pass' ? 'var(--green)' : st === 'warn' ? 'var(--yellow)' : 'var(--red)',
      );
      await loadToolsPage(false);
    } else {
      showToast(res.error || 'Lỗi kiểm tra kết nối', 'var(--red)');
    }
  } catch (err) {
    showToast(err?.message || 'Lỗi kiểm tra kết nối', 'var(--red)');
  } finally {
    state.testingId = '';
    renderToolsHub();
  }
}

async function loadDockerStatus(force = false) {
  try {
    const res = await apiJson(`/api/docker/status${force ? '?refresh=1' : ''}`);
    if (res && res.ok) {
      state.docker.status = res;
      renderToolsHub();
    }
  } catch (_) {
    // non-fatal; Docker status widget remains interactive
  }
}

async function runDockerStart(forceRam = false) {
  state.docker.busy = true;
  state.docker.action = 'start';
  renderToolsHub();
  try {
    const res = await apiJson('/api/docker/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ wait_ready: true, force_ram: forceRam, reason: 'manual' }),
    });
    if (res.status) state.docker.status = res.status;
    if (res.ok) {
      showToast(`✓ ${res.message || 'Docker Desktop đã sẵn sàng'}`, 'var(--green)');
      await loadToolsPage(false);
    } else if (res.requires_force_ram && !forceRam) {
      state.docker.busy = false;
      state.docker.action = '';
      renderToolsHub();
      if (window.confirm(`${res.error}\n\nBạn vẫn muốn khởi động Docker Desktop (Force RAM)?`)) {
        return runDockerStart(true);
      }
      return;
    } else {
      showToast(res.error || 'Không thể khởi động Docker Desktop', 'var(--red)');
    }
  } catch (err) {
    showToast(err?.message || 'Lỗi khởi động Docker Desktop', 'var(--red)');
  } finally {
    state.docker.busy = false;
    state.docker.action = '';
    renderToolsHub();
  }
}

async function runDockerStop(stopContainers = false) {
  state.docker.busy = true;
  state.docker.action = 'stop';
  renderToolsHub();
  try {
    const res = await apiJson('/api/docker/stop', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ stop_containers: stopContainers, reason: 'manual' }),
    });
    if (res.status) state.docker.status = res.status;
    if (res.ok) {
      showToast(`✓ ${res.message || 'Đã tắt Docker Desktop'}`, 'var(--green)');
      await loadToolsPage(false);
    } else if (res.requires_container_stop && !stopContainers) {
      state.docker.busy = false;
      state.docker.action = '';
      renderToolsHub();
      if (window.confirm(`${res.error}\n\nBạn có muốn dừng toàn bộ container đang chạy rồi tắt Docker Desktop?`)) {
        return runDockerStop(true);
      }
      return;
    } else {
      showToast(res.error || 'Không thể tắt Docker Desktop', 'var(--red)');
    }
  } catch (err) {
    showToast(err?.message || 'Lỗi tắt Docker Desktop', 'var(--red)');
  } finally {
    state.docker.busy = false;
    state.docker.action = '';
    renderToolsHub();
  }
}

async function saveDockerProjectPermission(slug, dockerPolicy) {
  if (!slug) return;
  state.docker.savingProject = slug;
  renderToolsHub();
  try {
    const res = await apiJson('/api/docker/project-permission', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ project: slug, docker_policy: dockerPolicy }),
    });
    if (res.ok) {
      if (state.docker.status && Array.isArray(res.projects)) {
        state.docker.status.projects = res.projects;
      }
      showToast(`✓ Đã cập nhật quyền Docker cho ${slug}: ${res.docker_policy?.access}`, 'var(--green)');
    } else {
      showToast(res.error || 'Lỗi cập nhật quyền Docker dự án', 'var(--red)');
    }
  } catch (err) {
    showToast(err?.message || 'Lỗi cập nhật quyền Docker dự án', 'var(--red)');
  } finally {
    state.docker.savingProject = '';
    renderToolsHub();
  }
}

async function saveCurrentDrawerConfig(root) {
  const c = getSelectedConnector();
  if (!c) return;

  const envOverrides = {};
  root.querySelectorAll('#th-env-list .th-kv-row').forEach((row) => {
    const k = row.querySelector('.th-env-k')?.value.trim();
    const v = row.querySelector('.th-env-v')?.value.trim();
    if (k && v) envOverrides[k] = v;
  });

  const headers = {};
  root.querySelectorAll('#th-headers-list .th-kv-row').forEach((row) => {
    const k = row.querySelector('.th-hdr-k')?.value.trim();
    const v = row.querySelector('.th-hdr-v')?.value.trim();
    if (k && v) headers[k] = v;
  });

  const boundAdapters = [];
  root.querySelectorAll('.th-bound-cb:checked').forEach((cb) => boundAdapters.push(cb.value));

  const scope = root.querySelector('#th-cfg-scope')?.value || 'global';
  const projects = (root.querySelector('#th-cfg-projects')?.value || '')
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);

  const payload = {
    connector_id: c.id,
    enabled: Boolean(c.enabled),
    env_overrides: envOverrides,
    headers,
    scope,
    projects,
    bound_adapters: boundAdapters,
    notes: root.querySelector('#th-cfg-notes')?.value.trim() || '',
  };

  const binEl = root.querySelector('#th-cfg-binary');
  if (binEl) payload.binary_override = binEl.value.trim();

  const trEl = root.querySelector('#th-cfg-transport');
  if (trEl) {
    const transport = trEl.value;
    payload.mcp_override = {
      transport,
      url: transport === 'stdio' ? '' : (root.querySelector('#th-cfg-url')?.value.trim() || ''),
      command: transport === 'stdio' ? (root.querySelector('#th-cfg-cmd')?.value.trim() || '') : '',
      args: transport === 'stdio' ? (root.querySelector('#th-cfg-args')?.value.trim() || '') : [],
    };
  }

  try {
    const res = await apiJson('/api/tools/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (res.ok) {
      showToast(`Đã lưu cấu hình ${c.name}`);
      await loadToolsPage(false);
    } else {
      showToast(res.error || 'Lỗi lưu cấu hình', 'var(--red)');
    }
  } catch (err) {
    showToast(err?.message || 'Lỗi lưu cấu hình', 'var(--red)');
  }
}

// Escape key closes drawer or modal (only while Tools page is active)
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  const page = document.getElementById('page-tools');
  if (!page || !page.classList.contains('active')) return;
  if (state.modalOpen) {
    state.modalOpen = false;
    renderToolsHub();
  } else if (state.selectedId) {
    state.selectedId = '';
    renderToolsHub();
  }
});

window.sfToolsHub = {
  loadToolsPage,
  updateToolsNavBadge,
};

// Auto-hydrate when landing directly on /tools (avoids module load race with inline initApp)
if (document.getElementById('page-tools')?.classList.contains('active')) {
  loadToolsPage();
} else {
  const badge = document.getElementById('nav-tools-badge');
  if (badge && badge.textContent === '—') {
    apiJson('/api/tools').then((d) => { if (d && d.ok) updateToolsNavBadge(d); }).catch(() => {});
  }
}
