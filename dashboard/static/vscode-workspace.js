// SoftwareFactory — Visual Studio Code Workspace UI
// Full per-project IDE workspace with resizable panes, split editors, file explorer,
// search, git diff/timeline, integrated scoped terminal, and docked multi-CLI AI Chat.

import { renderAntigravityChat, renderMarkdown } from './agent-chat.js?v=29';
import { mountWorkspaceBrowser } from './workspace-browser.js?v=6';

const CSRF_HEADER = { 'X-SF-Requested-With': 'SoftwareFactory' };
const LAYOUT_KEY = 'sf_vsc_layout_v1';
const PROJ_KEY_PREFIX = 'sf_vsc_proj_v1:';

const DEFAULT_LAYOUT = {
  leftW: 256,
  rightW: 400,
  bottomH: 210,
  splitRatio: 0.5,
  outlineH: 150,
  timelineH: 150,
  leftVisible: true,
  rightVisible: true,
  bottomVisible: true,
  bottomMaximized: false,
  rightMaximized: false,
  sidebarsSwapped: false,
  activity: 'explorer',
  bottomTab: 'problems',
  secTab: 'chat',
  secAdapterId: '',
  outlineOpen: false,
  timelineOpen: false,
  fontSize: 13,
  tabSize: 2,
  wordWrap: false,
  minimap: true,
  lastProject: '',
};

const SVG = {
  explorer: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>',
  search: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="7"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>',
  git: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><circle cx="18" cy="18" r="3"/><circle cx="6" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><path d="M6 9v6"/><path d="M18 15a9 9 0 0 0-9-9"/></svg>',
  runs: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><polygon points="6 4 20 12 6 20 6 4"/></svg>',
  projects: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>',
  settings: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.85 1 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>',
  arrowLeft: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><line x1="19" y1="12" x2="5" y2="12"/><polyline points="12 19 5 12 12 5"/></svg>',
  arrowRight: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><line x1="5" y1="12" x2="19" y2="12"/><polyline points="12 5 19 12 12 19"/></svg>',
  layoutLeft: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><rect x="3" y="4" width="18" height="16" rx="2"/><rect x="3" y="4" width="6" height="16" rx="1" fill="currentColor" fill-opacity="0.35"/></svg>',
  layoutBottom: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><rect x="3" y="4" width="18" height="16" rx="2"/><rect x="3" y="14" width="18" height="6" rx="1" fill="currentColor" fill-opacity="0.35"/></svg>',
  layoutRight: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><rect x="3" y="4" width="18" height="16" rx="2"/><rect x="15" y="4" width="6" height="16" rx="1" fill="currentColor" fill-opacity="0.35"/></svg>',
  swap: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><polyline points="17 1 21 5 17 9"/><path d="M3 5h18"/><polyline points="7 23 3 19 7 15"/><path d="M21 19H3"/></svg>',
  chevron: '<svg viewBox="0 0 16 16" fill="currentColor" width="12" height="12"><path d="M6 4l4 4-4 4V4z"/></svg>',
  newFile: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="12" y1="18" x2="12" y2="12"/><line x1="9" y1="15" x2="15" y2="15"/></svg>',
  newFolder: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/><line x1="12" y1="11" x2="12" y2="17"/><line x1="9" y1="14" x2="15" y2="14"/></svg>',
  refresh: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><polyline points="21 3 21 9 15 9"/></svg>',
  collapseAll: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="4" width="16" height="16" rx="2"/><line x1="8" y1="12" x2="16" y2="12"/></svg>',
  splitRight: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="2"/><line x1="12" y1="4" x2="12" y2="20"/></svg>',
  preview: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>',
  globe: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M3 12h18"/><path d="M12 3a13.5 13.5 0 0 1 3.6 9A13.5 13.5 0 0 1 12 21a13.5 13.5 0 0 1-3.6-9A13.5 13.5 0 0 1 12 3z"/></svg>',
  save: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/><polyline points="17 21 17 13 7 13 7 21"/><polyline points="7 3 7 8 15 8"/></svg>',
  spark: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9L12 3z"/></svg>',
  history: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15 15"/></svg>',
  plus: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>',
  close: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>',
  expandBox: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M8 3H5a2 2 0 0 0-2 2v3"/><path d="M21 8V5a2 2 0 0 0-2-2h-3"/><path d="M3 16v3a2 2 0 0 0 2 2h3"/><path d="M16 21h3a2 2 0 0 0 2-2v-3"/></svg>',
  shrinkBox: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M8 3v3a2 2 0 0 1-2 2H3"/><path d="M21 8h-3a2 2 0 0 1-2-2V3"/><path d="M3 16h3a2 2 0 0 1 2 2v3"/><path d="M16 21v-3a2 2 0 0 1 2-2h3"/></svg>',
  chevronUp: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="18 15 12 9 6 15"/></svg>',
  chevronDown: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>',
  trash: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/></svg>',
  command: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M18 3a3 3 0 0 0-3 3v12a3 3 0 0 0 3 3 3 3 0 0 0 3-3 3 3 0 0 0-3-3H6a3 3 0 0 0-3 3 3 3 0 0 0 3 3 3 3 0 0 0 3-3V6a3 3 0 0 0-3-3 3 3 0 0 0-3 3 3 3 0 0 0 3 3h12a3 3 0 0 0 3-3 3 3 0 0 0-3-3z"/></svg>',
  vscodeMark: '<svg width="96" height="96" viewBox="0 0 64 64" fill="none"><path d="M46 6L23 27.5 11.5 18.5 7 21v22l4.5 2.5L23 36.5 46 58l11-5.2V11.2L46 6zm0 12.6v26.8L30.2 32 46 18.6z" fill="currentColor"/></svg>',
};

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function safeDecode(s) {
  try { return decodeURIComponent(s); } catch (_) { return String(s || ''); }
}

async function wsApi(url, opts = {}) {
  const headers = { ...CSRF_HEADER, ...(opts.headers || {}) };
  const res = await fetch(url, { ...opts, headers, credentials: 'same-origin' });
  if (res.status === 401) {
    window.location.href = '/login';
    throw new Error('Unauthorized');
  }
  const data = await res.json().catch(() => ({ ok: false, error: `HTTP ${res.status}` }));
  return { status: res.status, data };
}

function loadLayout() {
  let merged = { ...DEFAULT_LAYOUT };
  try {
    const raw = localStorage.getItem(LAYOUT_KEY);
    if (raw) {
      merged = { ...DEFAULT_LAYOUT, ...(JSON.parse(raw) || {}) };
      if (!['explorer', 'search', 'git'].includes(merged.activity)) {
        merged.activity = 'explorer';
      }
    }
  } catch (_) {}
  if (typeof window !== 'undefined' && window.innerWidth <= 768) {
    merged.leftVisible = false;
    merged.rightVisible = false;
    merged.bottomVisible = false;
  }
  return merged;
}

function saveLayout(layout) {
  try {
    localStorage.setItem(LAYOUT_KEY, JSON.stringify(layout));
  } catch (_) {}
}

function loadProjectState(slug) {
  const empty = {
    groups: [{ tabs: [], activeKey: null }],
    activeGroup: 0,
    expandedDirs: [],
    recentFiles: [],
    activeConvId: null,
    terminalCwd: '',
    terminalHistory: [],
  };
  if (!slug) return empty;
  try {
    const raw = localStorage.getItem(PROJ_KEY_PREFIX + slug);
    if (!raw) return empty;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') return empty;
    const groups = Array.isArray(parsed.groups) && parsed.groups.length
      ? parsed.groups.slice(0, 2).map((g) => ({
          tabs: Array.isArray(g.tabs) ? g.tabs.filter((t) => t && t.key && t.path) : [],
          activeKey: g.activeKey || null,
        }))
      : [{ tabs: [], activeKey: null }];
    return {
      groups,
      activeGroup: parsed.activeGroup === 1 && groups.length > 1 ? 1 : 0,
      expandedDirs: Array.isArray(parsed.expandedDirs) ? parsed.expandedDirs : [],
      recentFiles: Array.isArray(parsed.recentFiles) ? parsed.recentFiles.slice(0, 14) : [],
      activeConvId: parsed.activeConvId || null,
      terminalCwd: typeof parsed.terminalCwd === 'string' ? parsed.terminalCwd : '',
      terminalHistory: Array.isArray(parsed.terminalHistory) ? parsed.terminalHistory.slice(-50) : [],
    };
  } catch (_) {
    return empty;
  }
}

function saveProjectState(slug, ps) {
  if (!slug || !ps) return;
  try {
    localStorage.setItem(PROJ_KEY_PREFIX + slug, JSON.stringify({
      groups: ps.groups.map((g) => ({
        tabs: g.tabs.map((t) => ({
          key: t.key,
          kind: t.kind,
          path: t.path,
          title: t.title,
          mdPreview: Boolean(t.mdPreview),
        })),
        activeKey: g.activeKey || null,
      })),
      activeGroup: ps.activeGroup,
      expandedDirs: Array.from(ps.expandedDirs || []),
      recentFiles: (ps.recentFiles || []).slice(0, 14),
      activeConvId: ps.activeConvId || null,
      terminalCwd: ps.terminalCwd || '',
      terminalHistory: (ps.terminalHistory || []).slice(-50),
    }));
  } catch (_) {}
}

function fileIconInfo(name, kind = 'file') {
  if (kind === 'dir') return { text: '▸', color: '#dcb67a', isDir: true };
  const lower = String(name || '').toLowerCase();
  const ext = lower.includes('.') ? lower.split('.').pop() : '';
  if (lower === 'package.json') return { text: '{}', color: '#8bc34a' };
  if (lower === 'dockerfile' || lower.startsWith('dockerfile.')) return { text: 'DK', color: '#38bdf8' };
  if (lower === '.env' || lower.startsWith('.env.')) return { text: '⚙', color: '#eab308' };
  if (lower.startsWith('.git')) return { text: 'G', color: '#f97316' };
  switch (ext) {
    case 'ts': return { text: 'TS', color: '#3178c6' };
    case 'tsx': return { text: 'TX', color: '#38bdf8' };
    case 'js': case 'mjs': case 'cjs': return { text: 'JS', color: '#f1e05a' };
    case 'jsx': return { text: 'JX', color: '#61dafb' };
    case 'py': return { text: 'PY', color: '#4b8bbe' };
    case 'md': case 'mdx': return { text: 'M↓', color: '#519aba' };
    case 'json': case 'jsonc': return { text: '{}', color: '#cbcb41' };
    case 'yaml': case 'yml': return { text: '!', color: '#cb171e' };
    case 'html': case 'htm': return { text: '<>', color: '#e34c26' };
    case 'css': case 'scss': case 'less': return { text: '#', color: '#563d7c' };
    case 'sh': case 'zsh': case 'bash': return { text: '$_', color: '#89e051' };
    case 'sql': return { text: 'DB', color: '#e38c00' };
    case 'rs': return { text: 'RS', color: '#dea584' };
    case 'go': return { text: 'GO', color: '#00add8' };
    case 'toml': case 'ini': return { text: '⚙', color: '#9c9c9c' };
    case 'svg': case 'png': case 'jpg': case 'jpeg': case 'webp': return { text: 'IMG', color: '#a074c4' };
    default: return { text: '•', color: '#858585' };
  }
}

function prettyLanguage(lang) {
  const map = {
    javascript: 'JavaScript',
    javascriptreact: 'JavaScript JSX',
    typescript: 'TypeScript',
    typescriptreact: 'TypeScript JSX',
    python: 'Python',
    markdown: 'Markdown',
    json: 'JSON',
    jsonc: 'JSON with Comments',
    yaml: 'YAML',
    html: 'HTML',
    css: 'CSS',
    scss: 'SCSS',
    shellscript: 'Shell Script',
    sql: 'SQL',
    rust: 'Rust',
    go: 'Go',
    toml: 'TOML',
    dotenv: 'Dotenv (.env)',
    ini: 'INI',
    xml: 'XML',
    dockerfile: 'Dockerfile',
    ignore: 'Ignore',
    plaintext: 'Plain Text',
  };
  return map[lang] || lang || 'Plain Text';
}

// ── Syntax Highlighter (VS Code Dark+/Light+ palette, zero deps) ──

const CODE_TOKEN_RE = /\/\/[^\n]*|\/\*[\s\S]*?\*\/|#[^\n]*|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`|\b(?:import|export|from|default|return|if|else|elif|for|while|switch|case|break|continue|try|catch|finally|throw|raise|yield|await|async|with|as)\b|\b(?:const|let|var|function|class|extends|implements|interface|type|enum|new|def|lambda|pass|struct|fn|pub|mut|impl|trait|package|func|SELECT|FROM|WHERE|INSERT|INTO|UPDATE|DELETE|CREATE|TABLE|INDEX|JOIN|LEFT|INNER|ON|ORDER|BY|GROUP|LIMIT|AND|OR|true|false|null|undefined|None|True|False|self|this)\b|\b\d+(?:\.\d+)?\b/g;

function highlightCode(text, lang, findQuery = '', findCase = false, activeMatchIdx = -1) {
  const src = String(text ?? '');
  if (src.length > 180000) {
    return esc(src);
  }
  const l = String(lang || '').toLowerCase();

  // Compute Find-in-File match ranges on RAW text BEFORE HTML-escaping so entities are never corrupted
  const findRanges = [];
  if (findQuery) {
    try {
      const escapedQ = findQuery.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      const re = new RegExp(escapedQ, findCase ? 'g' : 'gi');
      let fm;
      while ((fm = re.exec(src)) !== null) {
        if (!fm[0].length) { re.lastIndex += 1; continue; }
        findRanges.push([fm.index, fm.index + fm[0].length, findRanges.length]);
      }
    } catch (_) {}
  }

  const escSlice = (start, end) => {
    if (start >= end) return '';
    if (!findRanges.length) return esc(src.slice(start, end));
    // Binary search for first range whose end > start
    let lo = 0;
    let hi = findRanges.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (findRanges[mid][1] <= start) lo = mid + 1;
      else hi = mid;
    }
    let out = '';
    let pos = start;
    for (let i = lo; i < findRanges.length; i += 1) {
      const [rStart, rEnd, idx] = findRanges[i];
      if (rStart >= end) break;
      const ovStart = rStart > pos ? rStart : pos;
      const ovEnd = rEnd < end ? rEnd : end;
      if (ovStart > pos) out += esc(src.slice(pos, ovStart));
      if (ovEnd > ovStart) {
        const cls = idx === activeMatchIdx ? 'vsc-hl-find-cur' : 'vsc-hl-find';
        out += `<span class="${cls}">${esc(src.slice(ovStart, ovEnd))}</span>`;
        pos = ovEnd;
      }
    }
    if (pos < end) out += esc(src.slice(pos, end));
    return out;
  };

  let html = '';
  if (l === 'markdown') {
    const mdInlineRe = /`([^`]+)`|\*\*([^*]+)\*\*|(https?:\/\/[^\s`)]+)/g;
    const lines = src.split('\n');
    let lineOff = 0;
    html = lines.map((line) => {
      const startOff = lineOff;
      lineOff += line.length + 1;
      if (/^#{1,6}\s/.test(line)) {
        return `<span class="vsc-hl-md-h">${escSlice(startOff, startOff + line.length)}</span>`;
      }
      if (/^\s*```/.test(line)) {
        return `<span class="vsc-hl-cm">${escSlice(startOff, startOff + line.length)}</span>`;
      }
      const parts = [];
      let last = 0;
      mdInlineRe.lastIndex = 0;
      let m;
      while ((m = mdInlineRe.exec(line)) !== null) {
        if (m.index > last) parts.push(escSlice(startOff + last, startOff + m.index));
        const tok = m[0];
        const cls = tok.startsWith('`') ? 'vsc-hl-str' : tok.startsWith('**') ? 'vsc-hl-kw' : 'vsc-hl-type';
        parts.push(`<span class="${cls}">${escSlice(startOff + m.index, startOff + m.index + tok.length)}</span>`);
        last = m.index + tok.length;
      }
      if (last < line.length) parts.push(escSlice(startOff + last, startOff + line.length));
      return parts.join('');
    }).join('\n');
  } else if (l === 'json' || l === 'jsonc') {
    const jsonRe = /\/\/[^\n]*|"(?:\\.|[^"\\\n])*"(?=\s*:)|"(?:\\.|[^"\\\n])*"|\b(?:true|false|null)\b|-?\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b/g;
    const parts = [];
    let last = 0;
    let m;
    while ((m = jsonRe.exec(src)) !== null) {
      if (m.index > last) parts.push(escSlice(last, m.index));
      const tok = m[0];
      let cls = 'vsc-hl-num';
      if (tok.startsWith('//')) cls = 'vsc-hl-cm';
      else if (tok[0] === '"') {
        const after = src.slice(m.index + tok.length);
        cls = /^\s*:/.test(after) ? 'vsc-hl-key' : 'vsc-hl-str';
      } else if (/^[tfn]/.test(tok)) cls = 'vsc-hl-kw';
      parts.push(`<span class="${cls}">${escSlice(m.index, m.index + tok.length)}</span>`);
      last = m.index + tok.length;
    }
    if (last < src.length) parts.push(escSlice(last, src.length));
    html = parts.join('');
  } else if (l === 'yaml' || l === 'toml' || l === 'dotenv' || l === 'ini') {
    const lines = src.split('\n');
    let lineOff = 0;
    html = lines.map((line) => {
      const startOff = lineOff;
      lineOff += line.length + 1;
      if (/^\s*#/.test(line)) return `<span class="vsc-hl-cm">${escSlice(startOff, startOff + line.length)}</span>`;
      const kv = line.match(/^(\s*(?:export\s+|-?\s*))([A-Za-z0-9_.-]+)(\s*[:=])(.*)$/);
      if (kv) {
        const o1 = startOff + kv[1].length;
        const o2 = o1 + kv[2].length;
        const o3 = o2 + kv[3].length;
        return `${escSlice(startOff, o1)}<span class="vsc-hl-key">${escSlice(o1, o2)}</span>${escSlice(o2, o3)}<span class="vsc-hl-str">${escSlice(o3, startOff + line.length)}</span>`;
      }
      return escSlice(startOff, startOff + line.length);
    }).join('\n');
  } else if (l === 'plaintext' || l === 'ignore') {
    html = escSlice(0, src.length);
  } else {
    const parts = [];
    let last = 0;
    CODE_TOKEN_RE.lastIndex = 0;
    const ctrlSet = new Set([
      'import', 'export', 'from', 'default', 'return', 'if', 'else', 'elif', 'for', 'while',
      'switch', 'case', 'break', 'continue', 'try', 'catch', 'finally', 'throw', 'raise',
      'yield', 'await', 'async', 'with', 'as',
    ]);
    let m;
    while ((m = CODE_TOKEN_RE.exec(src)) !== null) {
      if (m.index > last) parts.push(escSlice(last, m.index));
      const tok = m[0];
      let cls = 'vsc-hl-kw';
      if (tok.startsWith('//') || tok.startsWith('/*') || (tok.startsWith('#') && ['python', 'shellscript', 'ruby'].includes(l))) {
        cls = 'vsc-hl-cm';
      } else if (tok.startsWith('#')) {
        parts.push(escSlice(m.index, m.index + tok.length));
        last = m.index + tok.length;
        continue;
      } else if (tok[0] === '"' || tok[0] === "'" || tok[0] === '`') {
        cls = 'vsc-hl-str';
      } else if (/^\d/.test(tok)) {
        cls = 'vsc-hl-num';
      } else if (ctrlSet.has(tok)) {
        cls = 'vsc-hl-ctrl';
      }
      parts.push(`<span class="${cls}">${escSlice(m.index, m.index + tok.length)}</span>`);
      last = m.index + tok.length;
    }
    if (last < src.length) parts.push(escSlice(last, src.length));
    html = parts.join('');
  }

  return html + '\n';
}

// ── Outline Symbol Extractor ─────────────────────────────────

function extractOutlineSymbols(content, language) {
  const lines = String(content || '').split('\n');
  const syms = [];
  const lang = String(language || '').toLowerCase();

  for (let i = 0; i < lines.length && syms.length < 200; i += 1) {
    const ln = lines[i];
    const lineNo = i + 1;
    if (lang === 'markdown') {
      const m = ln.match(/^(#{1,4})\s+(.+)/);
      if (m) syms.push({ kind: `H${m[1].length}`, name: m[2].trim(), line: lineNo, depth: m[1].length - 1 });
    } else if (lang === 'python') {
      const mc = ln.match(/^(\s*)class\s+([A-Za-z0-9_]+)/);
      if (mc) { syms.push({ kind: 'cls', name: mc[2], line: lineNo, depth: Math.floor(mc[1].length / 4) }); continue; }
      const mf = ln.match(/^(\s*)(?:async\s+)?def\s+([A-Za-z0-9_]+)/);
      if (mf) syms.push({ kind: 'fn', name: mf[2], line: lineNo, depth: Math.floor(mf[1].length / 4) });
    } else if (lang === 'json' || lang === 'jsonc') {
      const mj = ln.match(/^(\s{0,4})"([^"]+)"\s*:/);
      if (mj) syms.push({ kind: 'key', name: mj[2], line: lineNo, depth: mj[1].length > 2 ? 1 : 0 });
    } else if (lang === 'yaml') {
      const my = ln.match(/^([A-Za-z0-9_.-]+):/);
      if (my) syms.push({ kind: 'key', name: my[1], line: lineNo, depth: 0 });
    } else {
      const mc = ln.match(/^\s*(?:export\s+)?(?:default\s+)?class\s+([A-Za-z0-9_]+)/);
      if (mc) { syms.push({ kind: 'cls', name: mc[1], line: lineNo, depth: 0 }); continue; }
      const mf = ln.match(/^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z0-9_]+)/);
      if (mf) { syms.push({ kind: 'fn', name: mf[1], line: lineNo, depth: 0 }); continue; }
      const ma = ln.match(/^\s*(?:export\s+)?(?:const|let)\s+([A-Za-z0-9_]+)\s*=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z0-9_]+)\s*=>/);
      if (ma) { syms.push({ kind: 'fn', name: ma[1], line: lineNo, depth: 0 }); continue; }
      const mi = ln.match(/^\s*(?:export\s+)?(?:interface|type)\s+([A-Za-z0-9_]+)/);
      if (mi) syms.push({ kind: 'type', name: mi[1], line: lineNo, depth: 0 });
    }
  }
  return syms;
}

function parseClientDiagnostics(content, language, filePath) {
  const diags = [];
  if (language === 'json' && String(content || '').trim()) {
    try {
      JSON.parse(content);
    } catch (err) {
      diags.push({
        id: `json-syntax:${filePath}`,
        severity: 'error',
        source: 'json-parser',
        message: err.message,
        file: filePath,
        line: 1,
      });
    }
  }
  return diags;
}

// ── Main VS Code Workspace Controller ────────────────────────

let _activeCleanup = null;
let _activeController = null;
let _workspaceMountSeq = 0;

export function cleanupWorkspace() {
  _workspaceMountSeq += 1;
  if (typeof _activeCleanup === 'function') {
    try { _activeCleanup(); } catch (_) {}
    _activeCleanup = null;
  }
  _activeController = null;
}

export async function loadWorkspacePage(initialProject = null) {
  const rootEl = document.getElementById('vsc-workspace-root');
  if (!rootEl) return;

  // If already mounted and switching project via route/button, just switch cleanly!
  if (_activeController && _activeController.isMountedIn(rootEl)) {
    if (initialProject && initialProject !== _activeController.getProject()) {
      await _activeController.switchProject(initialProject);
    }
    return;
  }

  cleanupWorkspace();
  const mountSeq = ++_workspaceMountSeq;
  let mountAborted = false;
  _activeCleanup = () => {
    mountAborted = true;
  };
  const isStaleMount = () => mountAborted || mountSeq !== _workspaceMountSeq || !rootEl.isConnected;

  const layout = loadLayout();
  let projects = [];
  try {
    const { data } = await wsApi('/api/projects');
    projects = Array.isArray(data) ? data : [];
  } catch (_) {
    projects = [];
  }
  if (isStaleMount()) return;

  const pickProject = () => {
    if (initialProject && projects.some((p) => p.name === initialProject)) return initialProject;
    if (layout.lastProject && projects.some((p) => p.name === layout.lastProject)) return layout.lastProject;
    const active = projects.find((p) => p.status === 'active');
    return active?.name || projects[0]?.name || '';
  };

  const state = {
    disposed: false,
    loadToken: 0,
    projects,
    project: pickProject(),
    layout,
    // Per-project runtime state
    ps: null,
    projectRootPath: '',
    treeNodes: [], // top-level tree nodes
    treeCache: new Map(), // dirPath -> children array
    expandedDirs: new Set(),
    selectedTreePath: '',
    selectedTreeKind: '',
    treeClipboard: null, // { mode: 'copy' | 'cut', path: string, kind: 'file' | 'dir' }
    buffers: new Map(), // key -> { key, kind, path, title, content, savedContent, mtime_ms, language, eol, encoding, dirty, binary, readonly, message, diffText, cursorLine, cursorCol, scrollTop, mdPreview }
    git: { is_git: false, branch: '', ahead: 0, behind: 0, changes: [], commits: [] },
    fileTimeline: [],
    diagnostics: [],
    runs: [],
    outputLogs: [],
    debugLogs: [],
    terminalEntries: [],
    terminalRunning: false,
    terminalHistIdx: -1,
    searchQuery: '',
    searchCase: false,
    searchRegex: false,
    searchGlob: '',
    searchResults: [],
    searchFilesCount: 0,
    searchLoading: false,
    panelFilter: '',
    projectFilter: '',
    navBack: [],
    navForward: [],
    findOpen: false,
    findQuery: '',
    findCase: false,
    findMatches: [],
    findIdx: 0,
    paletteOpen: false,
    paletteMode: 'files', // 'files' | 'commands' | 'projects' | 'goto'
    paletteQuery: '',
    paletteSelected: 0,
    allProjectFiles: [],
    settingsOpen: false,
    chatMountedProject: null,
    browserInstances: new Map(),
  };

  function destroyAllBrowserInstances({ stopChrome = false } = {}) {
    for (const inst of state.browserInstances.values()) {
      try { inst.ctrl?.destroy({ stopChrome }); } catch (_) {}
      try { inst.hostEl?.remove(); } catch (_) {}
    }
    state.browserInstances.clear();
  }

  function logOutput(channel, msg) {
    const ts = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
    state.outputLogs.push({ ts, channel, msg });
    if (state.outputLogs.length > 300) state.outputLogs.shift();
    if (state.layout.bottomTab === 'output') renderBottomPanelBody();
  }

  function currentProjectObj() {
    return state.projects.find((p) => p.name === state.project) || null;
  }

  function activeGroupObj() {
    if (!state.ps) return { tabs: [], activeKey: null };
    return state.ps.groups[state.ps.activeGroup] || state.ps.groups[0];
  }

  function activeBuffer() {
    const g = activeGroupObj();
    if (!g || !g.activeKey) return null;
    return state.buffers.get(g.activeKey) || null;
  }

  function persistCurrentProject() {
    if (!state.project || !state.ps) return;
    state.ps.expandedDirs = Array.from(state.expandedDirs);
    saveProjectState(state.project, state.ps);
  }

  function syncUrlForProject(slug, replace = false) {
    if (!slug) return;
    const url = `/workspace/${encodeURIComponent(slug)}`;
    if (window.location.pathname === url) return;
    try {
      if (replace) window.history.replaceState({ url }, '', url);
      else window.history.pushState({ url }, '', url);
    } catch (_) {}
  }

  // ── Base Shell Skeleton (rendered once; sub-regions update incrementally!) ──

  rootEl.innerHTML = `
    <div class="vsc-shell" id="vsc-shell" style="--vsc-font-size:${layout.fontSize}px;--vsc-tab-size:${layout.tabSize}">
      <!-- Top Title Bar -->
      <header class="vsc-titlebar" id="vsc-titlebar">
        <div class="vsc-tb-left">
          <button type="button" class="vsc-icon-btn" id="vsc-nav-back" title="Go Back" aria-label="Go Back" disabled>${SVG.arrowLeft}</button>
          <button type="button" class="vsc-icon-btn" id="vsc-nav-fwd" title="Go Forward" aria-label="Go Forward" disabled>${SVG.arrowRight}</button>
          <button type="button" class="vsc-proj-switcher-btn" id="vsc-proj-switcher" title="Switch Project Workspace (@project)">
            <span class="vsc-proj-dot" id="vsc-proj-dot"></span>
            <span class="vsc-proj-switcher-name" id="vsc-proj-name">Select project</span>
            <span style="opacity:.6;font-size:10px">▾</span>
          </button>
        </div>
        <div class="vsc-tb-center">
          <button type="button" class="vsc-cmd-pill" id="vsc-cmd-pill" title="Quick Open Files (⌘P) · Commands (⇧⌘P) · Switch Project (@)">
            ${SVG.search}
            <span class="vsc-cmd-pill-text" id="vsc-cmd-pill-text">Search files or commands...</span>
            <span class="vsc-cmd-pill-kbd">⌘P</span>
          </button>
        </div>
        <div class="vsc-tb-right">
          <button type="button" class="vsc-tb-chip vsc-tb-preview-btn" id="vsc-open-browser" title="Mở Browser Preview tích hợp để test UI &amp; comment gửi AI (⇧⌘U)">${SVG.globe}<span>Preview</span></button>
          <button type="button" class="vsc-tb-chip" id="vsc-open-overview" title="Open Project Dashboard Overview">Overview ↗</button>
          <span class="vsc-tb-sep"></span>
          <button type="button" class="vsc-icon-btn" id="vsc-toggle-left" title="Toggle Primary Side Bar (⌘B)" aria-label="Toggle Primary Side Bar">${SVG.layoutLeft}</button>
          <button type="button" class="vsc-icon-btn" id="vsc-toggle-bottom" title="Toggle Bottom Panel (⌘J)" aria-label="Toggle Panel">${SVG.layoutBottom}</button>
          <button type="button" class="vsc-icon-btn" id="vsc-toggle-right" title="Toggle AI Chat Side Bar (⌥⌘B)" aria-label="Toggle AI Chat Side Bar">${SVG.layoutRight}</button>
          <button type="button" class="vsc-icon-btn" id="vsc-swap-sidebars" title="Swap Left / Right Sidebars" aria-label="Swap Sidebars">${SVG.swap}</button>
          <button type="button" class="vsc-icon-btn" id="vsc-act-settings" title="Workspace Settings" aria-label="Workspace Settings">${SVG.settings}</button>
        </div>
      </header>

      <!-- Main Workbench Body -->
      <div class="vsc-body" id="vsc-body">
        <!-- Primary Sidebar (Compact Top View Tabs: Files / Search / Git) -->
        <aside class="vsc-primary-sidebar" id="vsc-primary-sidebar" aria-label="Primary Sidebar">
          <div class="vsc-pri-tabs" id="vsc-pri-tabs" role="tablist" aria-label="Workspace Views">
            <button type="button" class="vsc-pri-tab" data-act="explorer" role="tab" title="Explorer (⇧⌘E)" aria-label="Explorer">
              ${SVG.explorer}<span>Files</span>
            </button>
            <button type="button" class="vsc-pri-tab" data-act="search" role="tab" title="Search across files (⇧⌘F)" aria-label="Search">
              ${SVG.search}<span>Search</span>
            </button>
            <button type="button" class="vsc-pri-tab" data-act="git" role="tab" title="Source Control (Git)" aria-label="Source Control">
              ${SVG.git}<span>Git</span>
              <span class="vsc-pri-badge" id="vsc-git-act-badge" style="display:none">0</span>
            </button>
          </div>
          <div class="vsc-pri-body" id="vsc-pri-body"></div>
        </aside>

        <!-- Left Resizable Sash -->
        <div class="vsc-sash-v" id="vsc-sash-left" role="separator" aria-orientation="vertical" title="Drag to resize · Double-click to reset"></div>

        <!-- Center Editors + Bottom Panel -->
        <div class="vsc-center" id="vsc-center">
          <div class="vsc-editors-area" id="vsc-editors-area"></div>
          <div class="vsc-sash-h" id="vsc-sash-bottom" role="separator" aria-orientation="horizontal" title="Drag to resize panel · Double-click to reset"></div>
          <section class="vsc-bottom-panel" id="vsc-bottom-panel" aria-label="Bottom Panel">
            <div class="vsc-panel-header">
              <div class="vsc-panel-tabs" id="vsc-panel-tabs">
                <button type="button" class="vsc-panel-tab" data-btab="problems">Problems <span class="vsc-panel-badge" id="vsc-prob-badge" style="display:none">0</span></button>
                <button type="button" class="vsc-panel-tab" data-btab="output">Output</button>
                <button type="button" class="vsc-panel-tab" data-btab="debug">Debug Console</button>
                <button type="button" class="vsc-panel-tab" data-btab="terminal">Terminal</button>
              </div>
              <div class="vsc-panel-tools">
                <input type="text" class="vsc-panel-filter" id="vsc-panel-filter" placeholder="Filter (e.g. text, **/*.ts...)" aria-label="Filter panel output">
                <button type="button" class="vsc-icon-btn" id="vsc-panel-clear" title="Clear" aria-label="Clear panel">${SVG.trash}</button>
                <button type="button" class="vsc-icon-btn" id="vsc-panel-max" title="Maximize Panel Size" aria-label="Maximize panel">${SVG.chevronUp}</button>
                <button type="button" class="vsc-icon-btn" id="vsc-panel-close" title="Close Panel (⌘J)" aria-label="Close panel">${SVG.close}</button>
              </div>
            </div>
            <div class="vsc-panel-body" id="vsc-panel-body"></div>
          </section>
        </div>

        <!-- Right Resizable Sash -->
        <div class="vsc-sash-v" id="vsc-sash-right" role="separator" aria-orientation="vertical" title="Drag to resize AI panel · Double-click to reset"></div>

        <!-- Secondary Sidebar (Codex / Claude Code Pill Tabs + AI Chat) -->
        <aside class="vsc-secondary-sidebar" id="vsc-secondary-sidebar" aria-label="AI Assistant Sidebar">
          <div class="vsc-sec-header">
            <div class="vsc-sec-tabs" id="vsc-sec-tabs" role="tablist" aria-label="AI CLI Providers">
              <button type="button" class="vsc-sec-tab active" data-sectab="chat">Chat</button>
            </div>
            <div class="vsc-pane-actions">
              <button type="button" class="vsc-icon-btn" id="vsc-sec-max" title="Maximize AI Side Bar" aria-label="Maximize AI Sidebar">${SVG.expandBox}</button>
              <button type="button" class="vsc-icon-btn" id="vsc-sec-close" title="Close AI Side Bar (⌥⌘B)" aria-label="Close AI Sidebar">${SVG.close}</button>
            </div>
          </div>
          <div class="vsc-sec-body">
            <div class="vsc-chat-host" id="vsc-chat-host"></div>
            <div class="vsc-runs-host" id="vsc-runs-host" style="display:none"></div>
          </div>
        </aside>
      </div>

      <!-- Bottom Status Bar -->
      <footer class="vsc-statusbar" id="vsc-statusbar">
        <div class="vsc-sb-left">
          <button type="button" class="vsc-sb-item accent" id="vsc-sb-project" title="Switch Project Workspace">🏭 <span id="vsc-sb-proj-text">—</span></button>
          <button type="button" class="vsc-sb-item" id="vsc-sb-git" title="Source Control">⎇ <span id="vsc-sb-branch">—</span></button>
          <button type="button" class="vsc-sb-item" id="vsc-sb-problems" title="Toggle Problems Panel">⊗ <span id="vsc-sb-err">0</span> ⚠ <span id="vsc-sb-warn">0</span></button>
        </div>
        <div class="vsc-sb-right">
          <button type="button" class="vsc-sb-item" id="vsc-sb-cursor" title="Go to Line (^G)">Ln 1, Col 1</button>
          <button type="button" class="vsc-sb-item" id="vsc-sb-indent" title="Toggle Spaces (2 / 4)">Spaces: 2</button>
          <span class="vsc-sb-item" id="vsc-sb-enc">UTF-8</span>
          <span class="vsc-sb-item" id="vsc-sb-eol">LF</span>
          <span class="vsc-sb-item" id="vsc-sb-lang">Plain Text</span>
          <button type="button" class="vsc-sb-item" id="vsc-sb-wrap" title="Toggle Word Wrap">Wrap: Off</button>
          <button type="button" class="vsc-sb-item" id="vsc-sb-cli" title="Active AI CLI (Click to toggle AI panel)">✳ <span id="vsc-sb-cli-name">AI</span></button>
          <button type="button" class="vsc-sb-item" id="vsc-sb-reset-layout" title="Reset Workspace Layout">Reset Layout</button>
        </div>
      </footer>

      <!-- Quick Open / Command Palette / Project Switcher -->
      <div class="vsc-palette-backdrop" id="vsc-palette-backdrop" role="dialog" aria-modal="true" aria-label="Command Palette">
        <div class="vsc-palette">
          <input type="text" class="vsc-palette-input" id="vsc-palette-input" placeholder="Search files by name (type > for commands, @ for projects, : for line)..." autocomplete="off">
          <div class="vsc-palette-list" id="vsc-palette-list"></div>
        </div>
      </div>

      <!-- Context Menu -->
      <div class="vsc-ctx-menu" id="vsc-ctx-menu" role="menu"></div>
    </div>
  `;

  const shellEl = rootEl.querySelector('#vsc-shell');
  const bodyEl = rootEl.querySelector('#vsc-body');
  const primaryEl = rootEl.querySelector('#vsc-primary-sidebar');
  const primaryBodyEl = rootEl.querySelector('#vsc-pri-body');
  const sashLeftEl = rootEl.querySelector('#vsc-sash-left');
  const editorsAreaEl = rootEl.querySelector('#vsc-editors-area');
  const sashBottomEl = rootEl.querySelector('#vsc-sash-bottom');
  const bottomPanelEl = rootEl.querySelector('#vsc-bottom-panel');
  const panelBodyEl = rootEl.querySelector('#vsc-panel-body');
  const centerEl = rootEl.querySelector('#vsc-center');
  const sashRightEl = rootEl.querySelector('#vsc-sash-right');
  const secondaryEl = rootEl.querySelector('#vsc-secondary-sidebar');
  const secTabsEl = rootEl.querySelector('#vsc-sec-tabs');
  const chatHostEl = rootEl.querySelector('#vsc-chat-host');
  const runsHostEl = rootEl.querySelector('#vsc-runs-host');
  const paletteBackdropEl = rootEl.querySelector('#vsc-palette-backdrop');
  const paletteInputEl = rootEl.querySelector('#vsc-palette-input');
  const paletteListEl = rootEl.querySelector('#vsc-palette-list');
  const ctxMenuEl = rootEl.querySelector('#vsc-ctx-menu');

  // ── Layout Application & Drag Sashes ─────────────────────────

  function applyLayout() {
    const L = state.layout;
    shellEl.style.setProperty('--vsc-font-size', `${L.fontSize}px`);
    shellEl.style.setProperty('--vsc-tab-size', `${L.tabSize}`);

    bodyEl.classList.toggle('sidebars-swapped', Boolean(L.sidebarsSwapped));

    primaryEl.classList.toggle('collapsed', !L.leftVisible);
    sashLeftEl.style.display = L.leftVisible ? '' : 'none';
    primaryEl.style.width = `${L.leftW}px`;

    const secMax = Boolean(L.rightVisible && L.rightMaximized);
    secondaryEl.classList.toggle('collapsed', !L.rightVisible);
    secondaryEl.classList.toggle('maximized', secMax);
    centerEl?.classList.toggle('hidden-for-max-sec', secMax);
    sashRightEl.style.display = (L.rightVisible && !secMax) ? '' : 'none';
    if (!secMax) {
      secondaryEl.style.width = `${L.rightW}px`;
    } else {
      secondaryEl.style.width = '';
    }
    const secMaxBtn = rootEl.querySelector('#vsc-sec-max');
    if (secMaxBtn) {
      secMaxBtn.innerHTML = secMax ? SVG.shrinkBox : SVG.expandBox;
      secMaxBtn.title = secMax ? 'Restore AI Side Bar Size' : 'Maximize AI Side Bar';
      secMaxBtn.classList.toggle('active', secMax);
    }

    bottomPanelEl.classList.toggle('collapsed', !L.bottomVisible);
    bottomPanelEl.classList.toggle('maximized', Boolean(L.bottomVisible && L.bottomMaximized));
    editorsAreaEl.classList.toggle('hidden-for-max-panel', Boolean(L.bottomVisible && L.bottomMaximized));
    sashBottomEl.style.display = (L.bottomVisible && !L.bottomMaximized) ? '' : 'none';
    if (!L.bottomMaximized) {
      bottomPanelEl.style.height = `${L.bottomH}px`;
    }

    // Update topbar toggle button active states
    rootEl.querySelector('#vsc-toggle-left')?.classList.toggle('active', Boolean(L.leftVisible));
    rootEl.querySelector('#vsc-toggle-bottom')?.classList.toggle('active', Boolean(L.bottomVisible));
    rootEl.querySelector('#vsc-toggle-right')?.classList.toggle('active', Boolean(L.rightVisible));
    rootEl.querySelector('#vsc-swap-sidebars')?.classList.toggle('active', Boolean(L.sidebarsSwapped));

    // Primary sidebar view tabs
    rootEl.querySelectorAll('.vsc-pri-tab[data-act]').forEach((btn) => {
      const isAct = Boolean(L.leftVisible && btn.dataset.act === L.activity);
      btn.classList.toggle('active', isAct);
      btn.setAttribute('aria-selected', isAct ? 'true' : 'false');
    });

    // Bottom panel tabs & max icon
    rootEl.querySelectorAll('.vsc-panel-tab[data-btab]').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.btab === L.bottomTab);
    });
    const maxBtn = rootEl.querySelector('#vsc-panel-max');
    if (maxBtn) {
      maxBtn.innerHTML = L.bottomMaximized ? SVG.chevronDown : SVG.chevronUp;
      maxBtn.title = L.bottomMaximized ? 'Restore Panel Size' : 'Maximize Panel Size';
    }
    const filterInput = rootEl.querySelector('#vsc-panel-filter');
    if (filterInput) {
      filterInput.style.display = (L.bottomTab === 'problems' || L.bottomTab === 'output') ? '' : 'none';
    }

    // Secondary tabs (dynamic CLI provider pills + Runs)
    if (secTabsEl) {
      secTabsEl.querySelectorAll('.vsc-sec-tab').forEach((btn) => {
        if (L.secTab === 'runs') {
          btn.classList.toggle('active', btn.dataset.sectab === 'runs');
        } else if (btn.dataset.cliAdapter) {
          btn.classList.toggle('active', btn.dataset.cliAdapter === L.secAdapterId);
        } else {
          btn.classList.toggle('active', btn.dataset.sectab === 'chat');
        }
      });
    }
    chatHostEl.style.display = L.secTab === 'chat' ? 'flex' : 'none';
    runsHostEl.style.display = L.secTab === 'runs' ? 'flex' : 'none';

    // Status bar toggles
    const indentEl = rootEl.querySelector('#vsc-sb-indent');
    if (indentEl) indentEl.textContent = `Spaces: ${L.tabSize}`;
    const wrapEl = rootEl.querySelector('#vsc-sb-wrap');
    if (wrapEl) wrapEl.textContent = `Wrap: ${L.wordWrap ? 'On' : 'Off'}`;

    saveLayout(L);
  }

  function attachDragSash(sashEl, { orientation, onStart, onMove, onEnd, onDoubleClick }) {
    if (!sashEl) return;
    sashEl.addEventListener('dblclick', (e) => {
      e.preventDefault();
      if (typeof onDoubleClick === 'function') onDoubleClick();
    });
    sashEl.addEventListener('pointerdown', (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      sashEl.setPointerCapture(e.pointerId);
      sashEl.classList.add('active');
      shellEl.classList.add('is-resizing', orientation === 'v' ? 'is-resizing-col' : 'is-resizing-row');
      const startCtx = typeof onStart === 'function' ? onStart(e) : {};
      let rafId = null;
      let latestEv = e;

      const handleMove = (ev) => {
        latestEv = ev;
        if (rafId !== null) return;
        rafId = requestAnimationFrame(() => {
          rafId = null;
          onMove(latestEv, startCtx);
        });
      };
      const handleUp = (ev) => {
        if (rafId !== null) {
          cancelAnimationFrame(rafId);
          rafId = null;
        }
        sashEl.classList.remove('active');
        shellEl.classList.remove('is-resizing', 'is-resizing-col', 'is-resizing-row');
        try { sashEl.releasePointerCapture(ev.pointerId); } catch (_) {}
        sashEl.removeEventListener('pointermove', handleMove);
        sashEl.removeEventListener('pointerup', handleUp);
        sashEl.removeEventListener('pointercancel', handleUp);
        if (typeof onEnd === 'function') onEnd(ev, startCtx);
      };
      sashEl.addEventListener('pointermove', handleMove);
      sashEl.addEventListener('pointerup', handleUp);
      sashEl.addEventListener('pointercancel', handleUp);
    });
  }

  // Left Primary Sidebar Sash
  attachDragSash(sashLeftEl, {
    orientation: 'v',
    onStart: (e) => ({ startX: e.clientX, startW: state.layout.leftW }),
    onMove: (e, ctx) => {
      const sign = state.layout.sidebarsSwapped ? -1 : 1;
      const rawW = ctx.startW + (e.clientX - ctx.startX) * sign;
      if (rawW < 105) {
        state.layout.leftVisible = false;
        applyLayout();
        return;
      }
      state.layout.leftVisible = true;
      state.layout.leftW = Math.max(165, Math.min(540, Math.round(rawW)));
      primaryEl.style.width = `${state.layout.leftW}px`;
    },
    onEnd: () => {
      applyLayout();
      redrawAllMinimaps();
    },
    onDoubleClick: () => {
      state.layout.leftW = DEFAULT_LAYOUT.leftW;
      state.layout.leftVisible = true;
      applyLayout();
      redrawAllMinimaps();
    },
  });

  // Right Secondary AI Sidebar Sash
  attachDragSash(sashRightEl, {
    orientation: 'v',
    onStart: (e) => ({ startX: e.clientX, startW: state.layout.rightW }),
    onMove: (e, ctx) => {
      const sign = state.layout.sidebarsSwapped ? 1 : -1;
      const rawW = ctx.startW + (e.clientX - ctx.startX) * sign;
      if (rawW < 170) {
        state.layout.rightVisible = false;
        applyLayout();
        return;
      }
      state.layout.rightVisible = true;
      state.layout.rightW = Math.max(260, Math.min(760, Math.round(rawW)));
      secondaryEl.style.width = `${state.layout.rightW}px`;
    },
    onEnd: () => {
      applyLayout();
      redrawAllMinimaps();
    },
    onDoubleClick: () => {
      state.layout.rightW = DEFAULT_LAYOUT.rightW;
      state.layout.rightVisible = true;
      applyLayout();
      redrawAllMinimaps();
    },
  });

  // Bottom Panel Sash
  attachDragSash(sashBottomEl, {
    orientation: 'h',
    onStart: (e) => ({ startY: e.clientY, startH: state.layout.bottomH, maxH: Math.floor(bodyEl.clientHeight * 0.78) }),
    onMove: (e, ctx) => {
      const rawH = ctx.startH + (ctx.startY - e.clientY);
      if (rawH < 64) {
        state.layout.bottomVisible = false;
        applyLayout();
        return;
      }
      state.layout.bottomVisible = true;
      state.layout.bottomMaximized = false;
      state.layout.bottomH = Math.max(100, Math.min(ctx.maxH, Math.round(rawH)));
      bottomPanelEl.style.height = `${state.layout.bottomH}px`;
    },
    onEnd: () => {
      applyLayout();
      redrawAllMinimaps();
    },
    onDoubleClick: () => {
      state.layout.bottomH = DEFAULT_LAYOUT.bottomH;
      state.layout.bottomVisible = true;
      state.layout.bottomMaximized = false;
      applyLayout();
      redrawAllMinimaps();
    },
  });

  // Secondary Sidebar drop zone for dragging files from Explorer into AI Chat
  secondaryEl.addEventListener('dragover', (e) => {
    if (e.dataTransfer?.types?.includes('application/x-vsc-file')) {
      e.preventDefault();
      secondaryEl.classList.add('is-file-drop');
    }
  });
  secondaryEl.addEventListener('dragleave', (e) => {
    if (!secondaryEl.contains(e.relatedTarget)) {
      secondaryEl.classList.remove('is-file-drop');
    }
  });
  secondaryEl.addEventListener('drop', (e) => {
    secondaryEl.classList.remove('is-file-drop');
    const relPath = e.dataTransfer?.getData('application/x-vsc-file');
    if (relPath) {
      e.preventDefault();
      mentionInChat(`@${relPath}`);
    }
  });

  // ── Chat Dock Integration ────────────────────────────────────

  function mentionInChat(text, attachments = []) {
    if (!state.layout.rightVisible) {
      state.layout.rightVisible = true;
    }
    state.layout.secTab = 'chat';
    applyLayout();
    if (chatHostEl._agApi && typeof chatHostEl._agApi.insertPrompt === 'function') {
      chatHostEl._agApi.insertPrompt(text, { focus: true, attachments });
      if (typeof window.toast === 'function') window.toast(`✨ Đã chèn nội dung vào AI Chat`);
    }
  }

  function sendToChat(text, attachments = []) {
    if (!state.layout.rightVisible) {
      state.layout.rightVisible = true;
    }
    state.layout.secTab = 'chat';
    applyLayout();
    if (chatHostEl._agApi && typeof chatHostEl._agApi.sendPrompt === 'function') {
      chatHostEl._agApi.sendPrompt(text, { attachments });
      if (typeof window.toast === 'function') window.toast('⚡ Đã gửi UI review cho AI Chat');
    } else if (chatHostEl._agApi && typeof chatHostEl._agApi.insertPrompt === 'function') {
      chatHostEl._agApi.insertPrompt(text, { focus: true, attachments });
    }
  }

  function openSourceFromPreview(rawFilePath, lineNo = 1) {
    if (!rawFilePath) return;
    let rel = String(rawFilePath).trim();
    const projPath = currentProjectObj()?.path || '';
    if (projPath && rel.startsWith(projPath)) {
      rel = rel.slice(projPath.length).replace(/^\/+/, '');
    } else {
      const m = rel.match(/\/(?:src|app|pages|components|dashboard|scripts|packages)\/.+$/);
      if (m) rel = m[0].replace(/^\/+/, '');
    }
    rel = rel.replace(/^\/+/, '');
    if (rel) {
      openFileTab(rel, { line: Number(lineNo) || 1, groupIdx: 0 });
    }
  }

  function renderSecondaryCliTabs(info) {
    if (!secTabsEl) return;
    const adapters = (info && Array.isArray(info.adapters)) ? info.adapters : [];
    const activeAid = (info && info.activeAdapterId) || state.layout.secAdapterId || (adapters[0]?.id || '');
    if (activeAid && state.layout.secAdapterId !== activeAid) {
      state.layout.secAdapterId = activeAid;
      saveLayout(state.layout);
    }

    const sbCliName = rootEl.querySelector('#vsc-sb-cli-name');
    if (sbCliName) {
      sbCliName.textContent = (info && info.activeAdapterLabel) || 'AI';
    }

    if (!adapters.length) {
      secTabsEl.innerHTML = `<button type="button" class="vsc-sec-tab ${state.layout.secTab === 'chat' ? 'active' : ''}" data-sectab="chat" role="tab">Chat</button>`;
    } else {
      secTabsEl.innerHTML = adapters.map((a) => {
        const isAct = state.layout.secTab === 'chat' && a.id === activeAid;
        return `<button type="button" class="vsc-sec-tab ${isAct ? 'active' : ''}" data-cli-adapter="${esc(a.id)}" role="tab" aria-selected="${isAct ? 'true' : 'false'}" title="${esc(a.fullLabel || a.label)}">${esc(a.label)}</button>`;
      }).join('');
    }

    secTabsEl.querySelectorAll('[data-cli-adapter]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const aid = btn.dataset.cliAdapter;
        if (!aid) return;
        state.layout.secTab = 'chat';
        state.layout.secAdapterId = aid;
        applyLayout();
        chatHostEl._agApi?.setAdapter?.(aid);
      });
    });
    secTabsEl.querySelectorAll('[data-sectab]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.layout.secTab = btn.dataset.sectab;
        applyLayout();
        if (state.layout.secTab === 'runs') renderSecondaryRuns();
      });
    });
  }

  async function mountSecondaryChat(force = false) {
    if (!state.project) {
      chatHostEl.innerHTML = '<div style="padding:18px;color:var(--vsc-text-muted);font-size:12px">Chọn một project để bắt đầu AI Chat.</div>';
      return;
    }
    if (!force && state.chatMountedProject === state.project && chatHostEl._agApi) return;
    state.chatMountedProject = state.project;
    await renderAntigravityChat(chatHostEl, {
      fixedProjectSlug: state.project,
      initialConvId: state.ps?.activeConvId || null,
      initialAdapterId: state.layout.secAdapterId || '',
      workspaceDock: true,
      getActiveFile: () => activeBuffer()?.path || '',
      onAdaptersReady: (info) => renderSecondaryCliTabs(info),
      onOpenFile: (rawPath, lineSpec) => {
        const cleaned = normalizeRelFromChat(rawPath);
        const lineMatch = String(lineSpec || '').match(/L?(\d+)/);
        const targetLine = lineMatch ? Number(lineMatch[1]) : null;
        if (cleaned) {
          openFileTab(cleaned, { line: targetLine });
        }
      },
      onConvChange: (convId) => {
        if (state.ps && state.ps.activeConvId !== convId) {
          state.ps.activeConvId = convId || null;
          persistCurrentProject();
        }
      },
    });
  }

  function normalizeRelFromChat(rawPath) {
    if (!rawPath) return '';
    let p = String(rawPath).trim();
    const proj = currentProjectObj();
    if (proj?.path && p.startsWith(proj.path)) {
      p = p.slice(proj.path.length).replace(/^\/+/, '');
    } else if (p.startsWith('/')) {
      const marker = `/${state.project}/`;
      const idx = p.indexOf(marker);
      if (idx >= 0) p = p.slice(idx + marker.length);
      else return '';
    }
    return p.replace(/^\.\//, '');
  }

  function renderSecondaryRuns() {
    const runs = state.runs || [];
    if (!runs.length) {
      runsHostEl.innerHTML = `
        <div style="color:var(--vsc-text-muted);font-size:12px;padding:10px 4px">
          Chưa có Control Plane Run nào cho <strong>${esc(state.project)}</strong>.
          <div style="margin-top:8px">
            <button type="button" class="vsc-tb-chip" id="vsc-runs-open-cp">⚡ Mở Control Plane ↗</button>
          </div>
        </div>
      `;
      runsHostEl.querySelector('#vsc-runs-open-cp')?.addEventListener('click', () => window.navigateTo?.('control-plane'));
      return;
    }
    runsHostEl.innerHTML = runs.map((r) => {
      const st = r.execution_status || r.status || 'unknown';
      const stColor = st === 'succeeded' ? 'var(--vsc-git-u)' : st === 'failed' ? 'var(--vsc-err)' : 'var(--vsc-accent-bright)';
      return `
        <div style="padding:8px 10px;border:1px solid var(--vsc-border-strong);border-radius:6px;background:var(--vsc-input-bg);display:flex;flex-direction:column;gap:5px">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
            <span class="mono" style="font-size:11px;color:var(--vsc-text-bright);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(r.id)}</span>
            <span class="mono" style="font-size:10px;color:${stColor};font-weight:700">${esc(st)}</span>
          </div>
          <div style="font-size:11px;color:var(--vsc-text-muted)">${esc(r.adapter_id || 'auto')} ${r.feature_id ? `· ${esc(r.feature_id)}` : ''}</div>
          <div style="display:flex;gap:5px">
            <button type="button" class="vsc-tb-chip" data-run-replay="${esc(r.id)}">🔎 Replay</button>
            <button type="button" class="vsc-tb-chip" data-run-diff="${esc(r.id)}" style="color:var(--vsc-git-u)">🔀 Diff</button>
          </div>
        </div>
      `;
    }).join('');

    runsHostEl.querySelectorAll('[data-run-replay]').forEach((b) => {
      b.addEventListener('click', () => window.sfControlPlane?.openReplayModal(b.dataset.runReplay));
    });
    runsHostEl.querySelectorAll('[data-run-diff]').forEach((b) => {
      b.addEventListener('click', () => window.sfDiffApproval?.openDiffApprovalModal(b.dataset.runDiff, () => refreshProjectMeta()));
    });
  }

  // ── Data Loaders (Per-Project) ───────────────────────────────

  async function loadTreeDir(relPath = '', depth = 2) {
    if (!state.project) return [];
    const { data } = await wsApi(
      `/api/workspace/${encodeURIComponent(state.project)}/tree?path=${encodeURIComponent(relPath)}&depth=${depth}`
    );
    if (!data || !data.ok) return [];
    if (data.root_path) {
      state.projectRootPath = String(data.root_path);
    }
    const indexNodes = (list) => {
      for (const n of list) {
        if (n.kind === 'dir' && n.loaded && Array.isArray(n.children)) {
          state.treeCache.set(n.path, n.children);
          indexNodes(n.children);
        }
      }
    };
    state.treeCache.set(relPath, data.entries || []);
    indexNodes(data.entries || []);
    if (relPath === '') {
      state.treeNodes = data.entries || [];
    }
    return data.entries || [];
  }

  async function refreshProjectMeta() {
    if (!state.project) return;
    const token = state.loadToken;
    const [gitRes, diagRes, filesRes] = await Promise.all([
      wsApi(`/api/workspace/${encodeURIComponent(state.project)}/git`).catch(() => ({ data: null })),
      wsApi(`/api/workspace/${encodeURIComponent(state.project)}/diagnostics`).catch(() => ({ data: null })),
      wsApi(`/api/projects/${encodeURIComponent(state.project)}/files?limit=200&include_env=1`).catch(() => ({ data: null })),
    ]);
    if (state.disposed || token !== state.loadToken) return;

    if (gitRes.data && gitRes.data.ok) {
      state.git = gitRes.data;
    }
    if (diagRes.data && diagRes.data.ok) {
      state.diagnostics = diagRes.data.problems || [];
      state.runs = diagRes.data.runs || [];
    }
    if (filesRes.data && filesRes.data.ok) {
      state.allProjectFiles = filesRes.data.files || [];
    }
    updateStatusBar();
    updateActivityBadges();
    renderSecondaryRuns();
    renderBottomPanelBody();
    if (state.layout.activity === 'git' || state.layout.activity === 'runs' || state.layout.timelineOpen) {
      renderPrimarySidebar();
    }
  }

  async function loadFileTimeline(relPath) {
    if (!state.project || !relPath || !state.git.is_git) {
      state.fileTimeline = state.git.commits || [];
      return;
    }
    const { data } = await wsApi(
      `/api/workspace/${encodeURIComponent(state.project)}/git/log?path=${encodeURIComponent(relPath)}&limit=15`
    ).catch(() => ({ data: null }));
    state.fileTimeline = (data && data.ok && data.commits?.length) ? data.commits : (state.git.commits || []);
    if (state.layout.activity === 'explorer' && state.layout.timelineOpen) {
      renderExplorerTimeline();
    }
  }

  // ── Switch Project Workspace (Per-Project Isolation Core!) ───

  async function switchProject(slug, { pushUrl = true } = {}) {
    if (!slug) return;
    const dirtyCount = Array.from(state.buffers.values()).filter((b) => b.dirty).length;
    if (dirtyCount > 0 && slug !== state.project) {
      const ok = window.confirm(`Project "${state.project}" có ${dirtyCount} file chưa lưu. Chuyển sang "${slug}"?`);
      if (!ok) return;
    }

    persistCurrentProject();
    state.loadToken += 1;
    const token = state.loadToken;

    state.project = slug;
    state.layout.lastProject = slug;
    saveLayout(state.layout);
    if (pushUrl) syncUrlForProject(slug);

    // Load isolated per-project state
    destroyAllBrowserInstances({ stopChrome: false });
    state.ps = loadProjectState(slug);
    state.expandedDirs = new Set(state.ps.expandedDirs || []);
    state.projectRootPath = '';
    state.treeNodes = [];
    state.treeCache = new Map();
    state.buffers = new Map();
    state.selectedTreePath = '';
    state.selectedTreeKind = '';
    state.treeClipboard = null;
    state.fileTimeline = [];
    state.searchResults = [];
    state.searchLoading = false;
    _searchToken += 1;
    state.terminalEntries = [];
    state.terminalRunning = false;
    state.terminalHistIdx = -1;
    state.navBack = [];
    state.navForward = [];
    state.findOpen = false;

    updateHeaderProjectUi();
    renderPrimarySidebar();
    renderEditorsArea();
    renderBottomPanelBody();
    logOutput('workspace', `Opened project workspace: ${slug}`);

    // Load tree + git + diagnostics + chat in parallel
    await loadTreeDir('', 2);
    if (state.disposed || token !== state.loadToken) return;

    // Re-expand saved folders in parallel (eliminates sequential await loop waterfall)
    const missingExpanded = Array.from(state.expandedDirs).filter((dirPath) => !state.treeCache.has(dirPath));
    if (missingExpanded.length) {
      await Promise.all(missingExpanded.map((dirPath) => loadTreeDir(dirPath, 1)));
    }
    if (state.disposed || token !== state.loadToken) return;
    renderPrimarySidebar();

    // Restore previously opened tabs for this project
    const tabsToHydrate = [];
    for (const g of state.ps.groups) {
      for (const t of g.tabs) {
        tabsToHydrate.push(t);
      }
    }
    if (tabsToHydrate.length) {
      await Promise.all(tabsToHydrate.map((t) => hydrateTabBuffer(t)));
      // Drop tabs that no longer exist on disk
      for (const g of state.ps.groups) {
        g.tabs = g.tabs.filter((t) => state.buffers.has(t.key));
        if (g.activeKey && !state.buffers.has(g.activeKey)) {
          g.activeKey = g.tabs[0]?.key || null;
        }
      }
      if (state.ps.groups.length > 1 && !state.ps.groups[1].tabs.length) {
        state.ps.groups.splice(1, 1);
        state.ps.activeGroup = 0;
      }
    } else {
      // Auto-open README.md or AGENTS.md on first visit for an inviting IDE experience
      const starter = ['AGENTS.md', 'README.md', 'package.json'].find((fn) =>
        state.treeNodes.some((n) => n.kind === 'file' && n.path === fn)
      );
      if (starter) {
        await openFileTab(starter, { recordHistory: false });
      }
    }

    if (state.disposed || token !== state.loadToken) return;
    renderEditorsArea();
    updateStatusBar();
    refreshProjectMeta();
    mountSecondaryChat(true);
  }

  function updateHeaderProjectUi() {
    const pObj = currentProjectObj();
    const dot = rootEl.querySelector('#vsc-proj-dot');
    if (dot) {
      dot.className = `vsc-proj-dot ${pObj?.status || 'active'}`;
    }
    const nameEl = rootEl.querySelector('#vsc-proj-name');
    if (nameEl) nameEl.textContent = state.project || 'No Project';
    const pillEl = rootEl.querySelector('#vsc-cmd-pill-text');
    if (pillEl) pillEl.textContent = state.project || 'Search files...';
    const sbProj = rootEl.querySelector('#vsc-sb-proj-text');
    if (sbProj) sbProj.textContent = state.project || '—';
  }

  function updateActivityBadges() {
    const gitBadge = rootEl.querySelector('#vsc-git-act-badge');
    const chgCount = (state.git.changes || []).length;
    if (gitBadge) {
      gitBadge.style.display = chgCount > 0 ? '' : 'none';
      gitBadge.textContent = String(chgCount);
    }
  }

  function allProblemsList() {
    const buf = activeBuffer();
    const localDiags = buf && buf.kind === 'file' && !buf.binary
      ? parseClientDiagnostics(buf.content, buf.language, buf.path)
      : [];
    return [...localDiags, ...(state.diagnostics || [])];
  }

  function updateStatusBar() {
    const sbBranch = rootEl.querySelector('#vsc-sb-branch');
    if (sbBranch) {
      if (state.git.is_git) {
        const dirtyMark = (state.git.changes || []).length ? `* (${state.git.changes.length})` : '';
        const ab = (state.git.ahead || state.git.behind) ? ` ↑${state.git.ahead}↓${state.git.behind}` : '';
        sbBranch.textContent = `${state.git.branch || 'HEAD'}${dirtyMark}${ab}`;
      } else {
        sbBranch.textContent = 'no git';
      }
    }

    const probs = allProblemsList();
    const errs = probs.filter((p) => ['error', 'critical', 'high'].includes(String(p.severity || '').toLowerCase())).length;
    const warns = probs.length - errs;
    const errEl = rootEl.querySelector('#vsc-sb-err');
    const warnEl = rootEl.querySelector('#vsc-sb-warn');
    const badgeEl = rootEl.querySelector('#vsc-prob-badge');
    if (errEl) errEl.textContent = String(errs);
    if (warnEl) warnEl.textContent = String(warns);
    if (badgeEl) {
      badgeEl.style.display = probs.length > 0 ? '' : 'none';
      badgeEl.textContent = String(probs.length);
    }

    const buf = activeBuffer();
    const curEl = rootEl.querySelector('#vsc-sb-cursor');
    const encEl = rootEl.querySelector('#vsc-sb-enc');
    const eolEl = rootEl.querySelector('#vsc-sb-eol');
    const langEl = rootEl.querySelector('#vsc-sb-lang');
    if (curEl) curEl.textContent = buf && buf.kind !== 'browser' ? `Ln ${buf.cursorLine || 1}, Col ${buf.cursorCol || 1}` : '—';
    if (encEl) encEl.textContent = buf?.encoding || 'UTF-8';
    if (eolEl) eolEl.textContent = buf?.eol || 'LF';
    if (langEl) langEl.textContent = buf ? (buf.kind === 'browser' ? 'Browser Preview' : (buf.kind === 'diff' ? 'Git Diff' : prettyLanguage(buf.language))) : 'Plain Text';
    const previewBtn = rootEl.querySelector('#vsc-open-browser');
    if (previewBtn) {
      const hasOpenBrowser = Boolean(state.ps?.groups?.some((g) => g.activeKey && state.buffers.get(g.activeKey)?.kind === 'browser'));
      previewBtn.classList.toggle('active', hasOpenBrowser);
    }

    const backBtn = rootEl.querySelector('#vsc-nav-back');
    const fwdBtn = rootEl.querySelector('#vsc-nav-fwd');
    if (backBtn) backBtn.disabled = state.navBack.length === 0;
    if (fwdBtn) fwdBtn.disabled = state.navForward.length === 0;
    chatHostEl._agApi?.refreshActiveFile?.();
  }

  // ── Primary Sidebar Views ────────────────────────────────────

  function renderPrimarySidebar() {
    const act = state.layout.activity;
    if (act === 'search') renderSearchView();
    else if (act === 'git') renderGitView();
    else renderExplorerView();
  }

  function buildTreeRowsHtml(nodes, depth = 0) {
    let html = '';
    for (const n of nodes || []) {
      const pad = 8 + depth * 13;
      const isSelected = state.selectedTreePath === n.path;
      const isCut = state.treeClipboard?.mode === 'cut' && state.treeClipboard.path === n.path;
      const gitCls = n.git ? `git-${n.git}` : '';
      const extraCls = [
        isSelected ? 'selected' : '',
        isCut ? 'is-cut' : '',
        n.ignored ? 'ignored' : '',
        n.protected ? 'protected' : '',
        gitCls,
      ].filter(Boolean).join(' ');

      if (n.kind === 'dir') {
        const isOpen = state.expandedDirs.has(n.path);
        html += `
          <div class="vsc-tree-row ${extraCls}" data-tree-path="${esc(n.path)}" data-tree-kind="dir" style="padding-left:${pad}px" title="${esc(n.path)}">
            <span class="vsc-tree-chev ${isOpen ? 'open' : ''}">${SVG.chevron}</span>
            <span class="vsc-tree-name">${esc(n.name)}</span>
            ${n.git ? `<span class="vsc-git-badge ${esc(n.git)}">●</span>` : ''}
          </div>
        `;
        if (isOpen) {
          const children = state.treeCache.get(n.path) || n.children || [];
          html += buildTreeRowsHtml(children, depth + 1);
        }
      } else {
        const ic = fileIconInfo(n.name, 'file');
        html += `
          <div class="vsc-tree-row ${extraCls}" data-tree-path="${esc(n.path)}" data-tree-kind="file" draggable="${n.protected ? 'false' : 'true'}" style="padding-left:${pad + 14}px" title="${esc(n.path)}">
            <span class="vsc-file-ic" style="color:${ic.color}">${esc(ic.text)}</span>
            <span class="vsc-tree-name">${esc(n.name)}</span>
            ${n.git ? `<span class="vsc-git-badge ${esc(n.git)}">${esc(n.git)}</span>` : ''}
          </div>
        `;
      }
    }
    return html;
  }

  function renderExplorerOutline() {
    const body = primaryEl.querySelector('#vsc-acc-outline-body');
    const cnt = primaryEl.querySelector('#vsc-acc-outline-cnt');
    if (!body) return;
    const buf = activeBuffer();
    if (!buf || buf.kind !== 'file' || buf.binary) {
      if (cnt) cnt.textContent = '';
      body.innerHTML = '<div style="padding:6px 12px;font-size:11.5px;color:var(--vsc-text-muted)">No symbols for current editor.</div>';
      return;
    }
    const syms = extractOutlineSymbols(buf.content, buf.language);
    if (cnt) cnt.textContent = syms.length ? String(syms.length) : '';
    if (!syms.length) {
      body.innerHTML = '<div style="padding:6px 12px;font-size:11.5px;color:var(--vsc-text-muted)">No outline symbols found.</div>';
      return;
    }
    body.innerHTML = syms.map((s) => `
      <div class="vsc-outline-item" data-jump-line="${s.line}" style="padding-left:${10 + s.depth * 10}px" title="Line ${s.line}: ${esc(s.name)}">
        <span class="vsc-sym-kind">${esc(s.kind)}</span>
        <span style="overflow:hidden;text-overflow:ellipsis">${esc(s.name)}</span>
      </div>
    `).join('');
    body.querySelectorAll('[data-jump-line]').forEach((el) => {
      el.addEventListener('click', () => jumpToLineInActiveEditor(Number(el.dataset.jumpLine)));
    });
  }

  function renderExplorerTimeline() {
    const body = primaryEl.querySelector('#vsc-acc-timeline-body');
    if (!body) return;
    const commits = state.fileTimeline.length ? state.fileTimeline : (state.git.commits || []);
    if (!commits.length) {
      body.innerHTML = '<div style="padding:6px 12px;font-size:11.5px;color:var(--vsc-text-muted)">No git history available.</div>';
      return;
    }
    body.innerHTML = commits.slice(0, 15).map((c) => `
      <div class="vsc-timeline-item" title="${esc(c.hash)} · ${esc(c.subject)}">
        <div class="vsc-timeline-subj">${esc(c.subject)}</div>
        <div class="vsc-timeline-meta">
          <span class="mono">${esc(c.hash)} · ${esc(c.author)}</span>
          <span>${esc(c.relative)}</span>
        </div>
      </div>
    `).join('');
  }

  function renderExplorerView() {
    const L = state.layout;
    primaryBodyEl.innerHTML = `
      <div class="vsc-pane-titlebar">
        <span>Explorer</span>
        <div class="vsc-pane-actions">
          <button type="button" class="vsc-icon-btn" id="vsc-exp-new-file" title="New File">${SVG.newFile}</button>
          <button type="button" class="vsc-icon-btn" id="vsc-exp-new-folder" title="New Folder">${SVG.newFolder}</button>
          <button type="button" class="vsc-icon-btn" id="vsc-exp-refresh" title="Refresh Explorer">${SVG.refresh}</button>
          <button type="button" class="vsc-icon-btn" id="vsc-exp-collapse" title="Collapse All Folders">${SVG.collapseAll}</button>
        </div>
      </div>
      <div class="vsc-accordion-stack">
        <div class="vsc-acc-section open is-flex" id="vsc-acc-files">
          <button type="button" class="vsc-acc-header" data-acc-toggle="files">
            <span class="vsc-acc-chev">${SVG.chevron}</span>
            <span class="vsc-acc-title">${esc(state.project || 'WORKSPACE')}</span>
          </button>
          <div class="vsc-acc-body" id="vsc-tree-root">
            ${state.treeNodes.length ? buildTreeRowsHtml(state.treeNodes, 0) : '<div style="padding:10px 14px;color:var(--vsc-text-muted);font-size:12px">Loading project files...</div>'}
          </div>
        </div>

        <div class="vsc-sash-h" id="vsc-sash-outline" style="display:${L.outlineOpen ? '' : 'none'}"></div>
        <div class="vsc-acc-section ${L.outlineOpen ? 'open is-fixed-open' : ''}" id="vsc-acc-outline" style="${L.outlineOpen ? `height:${L.outlineH}px` : ''}">
          <button type="button" class="vsc-acc-header" data-acc-toggle="outline">
            <span class="vsc-acc-chev">${SVG.chevron}</span>
            <span class="vsc-acc-title">Outline</span>
            <span class="vsc-acc-count" id="vsc-acc-outline-cnt"></span>
          </button>
          <div class="vsc-acc-body" id="vsc-acc-outline-body"></div>
        </div>

        <div class="vsc-sash-h" id="vsc-sash-timeline" style="display:${L.timelineOpen ? '' : 'none'}"></div>
        <div class="vsc-acc-section ${L.timelineOpen ? 'open is-fixed-open' : ''}" id="vsc-acc-timeline" style="${L.timelineOpen ? `height:${L.timelineH}px` : ''}">
          <button type="button" class="vsc-acc-header" data-acc-toggle="timeline">
            <span class="vsc-acc-chev">${SVG.chevron}</span>
            <span class="vsc-acc-title">Timeline</span>
          </button>
          <div class="vsc-acc-body" id="vsc-acc-timeline-body"></div>
        </div>
      </div>
    `;

    renderExplorerOutline();
    renderExplorerTimeline();

    // Header Actions
    primaryEl.querySelector('#vsc-exp-new-file')?.addEventListener('click', () => promptCreateEntry('file', selectedBaseDir()));
    primaryEl.querySelector('#vsc-exp-new-folder')?.addEventListener('click', () => promptCreateEntry('folder', selectedBaseDir()));
    primaryEl.querySelector('#vsc-exp-refresh')?.addEventListener('click', async () => {
      await loadTreeDir('', 2);
      for (const dirPath of Array.from(state.expandedDirs)) {
        await loadTreeDir(dirPath, 1);
      }
      renderExplorerView();
      refreshProjectMeta();
    });
    primaryEl.querySelector('#vsc-exp-collapse')?.addEventListener('click', () => {
      state.expandedDirs.clear();
      persistCurrentProject();
      renderExplorerView();
    });

    // Accordion toggles
    primaryEl.querySelector('[data-acc-toggle="outline"]')?.addEventListener('click', () => {
      state.layout.outlineOpen = !state.layout.outlineOpen;
      saveLayout(state.layout);
      renderExplorerView();
    });
    primaryEl.querySelector('[data-acc-toggle="timeline"]')?.addEventListener('click', () => {
      state.layout.timelineOpen = !state.layout.timelineOpen;
      saveLayout(state.layout);
      renderExplorerView();
      const buf = activeBuffer();
      if (state.layout.timelineOpen && buf) loadFileTimeline(buf.path);
    });

    // Explorer Sub-Sashes
    attachDragSash(primaryEl.querySelector('#vsc-sash-outline'), {
      orientation: 'h',
      onStart: (e) => ({ startY: e.clientY, startH: state.layout.outlineH }),
      onMove: (e, ctx) => {
        state.layout.outlineH = Math.max(70, Math.min(380, Math.round(ctx.startH + (ctx.startY - e.clientY))));
        const sec = primaryEl.querySelector('#vsc-acc-outline');
        if (sec) sec.style.height = `${state.layout.outlineH}px`;
      },
      onEnd: () => saveLayout(state.layout),
    });
    attachDragSash(primaryEl.querySelector('#vsc-sash-timeline'), {
      orientation: 'h',
      onStart: (e) => ({ startY: e.clientY, startH: state.layout.timelineH }),
      onMove: (e, ctx) => {
        state.layout.timelineH = Math.max(70, Math.min(380, Math.round(ctx.startH + (ctx.startY - e.clientY))));
        const sec = primaryEl.querySelector('#vsc-acc-timeline');
        if (sec) sec.style.height = `${state.layout.timelineH}px`;
      },
      onEnd: () => saveLayout(state.layout),
    });

    // Tree row interactions
    const treeRoot = primaryEl.querySelector('#vsc-tree-root');
    if (treeRoot) {
      treeRoot.setAttribute('tabindex', '-1');
      treeRoot.addEventListener('contextmenu', (e) => {
        if (e.target.closest('.vsc-tree-row')) return;
        e.preventDefault();
        showTreeRootContextMenu(e.clientX, e.clientY);
      });
    }
    treeRoot?.querySelectorAll('.vsc-tree-row').forEach((row) => {
      const rPath = row.dataset.treePath;
      const rKind = row.dataset.treeKind;

      row.addEventListener('click', async () => {
        state.selectedTreePath = rPath;
        state.selectedTreeKind = rKind;
        treeRoot?.focus({ preventScroll: true });
        if (rKind === 'dir') {
          if (state.expandedDirs.has(rPath)) {
            state.expandedDirs.delete(rPath);
          } else {
            state.expandedDirs.add(rPath);
            if (!state.treeCache.has(rPath)) {
              await loadTreeDir(rPath, 1);
            }
          }
          persistCurrentProject();
          renderExplorerView();
        } else {
          await openFileTab(rPath);
          renderExplorerView();
        }
      });

      row.addEventListener('contextmenu', (e) => {
        e.preventDefault();
        e.stopPropagation();
        state.selectedTreePath = rPath;
        state.selectedTreeKind = rKind;
        treeRoot?.querySelectorAll('.vsc-tree-row.selected').forEach((el) => el.classList.remove('selected'));
        row.classList.add('selected');
        treeRoot?.focus({ preventScroll: true });
        showTreeContextMenu(e.clientX, e.clientY, rPath, rKind);
      });

      if (rKind === 'file') {
        row.addEventListener('dragstart', (e) => {
          e.dataTransfer.setData('application/x-vsc-file', rPath);
          e.dataTransfer.effectAllowed = 'copyMove';
        });
      }
    });
  }

  function selectedBaseDir() {
    if (!state.selectedTreePath) return '';
    if (state.selectedTreeKind === 'dir' || state.treeCache.has(state.selectedTreePath)) return state.selectedTreePath;
    const idx = state.selectedTreePath.lastIndexOf('/');
    return idx > 0 ? state.selectedTreePath.slice(0, idx) : '';
  }

  function fullAbsPath(relPath) {
    const cleanRel = String(relPath || '').replace(/^\/+/, '');
    const root = (state.projectRootPath || currentProjectObj()?.path || '').replace(/\/+$/, '');
    if (!root) return cleanRel;
    return cleanRel ? `${root}/${cleanRel}` : root;
  }

  async function copyTextToClipboard(text, toastLabel = '') {
    const val = String(text ?? '');
    if (!val) return false;
    let ok = false;
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        await navigator.clipboard.writeText(val);
        ok = true;
      }
    } catch (_) {
      ok = false;
    }
    if (!ok) {
      try {
        const ta = document.createElement('textarea');
        ta.value = val;
        ta.setAttribute('readonly', '');
        ta.style.position = 'fixed';
        ta.style.top = '-9999px';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        ok = document.execCommand('copy');
        ta.remove();
      } catch (_) {
        ok = false;
      }
    }
    if (ok) {
      window.toast?.(`📋 ${toastLabel || 'Copied'}: ${val}`);
    } else {
      window.toast?.('⚠️ Không thể copy vào clipboard', 'var(--yellow)');
    }
    return ok;
  }

  function openInIntegratedTerminal(dirRel = '') {
    if (!state.ps) return;
    state.ps.terminalCwd = dirRel || '';
    persistCurrentProject();
    state.layout.bottomVisible = true;
    state.layout.bottomTab = 'terminal';
    applyLayout();
    renderBottomPanelBody();
    redrawAllMinimaps();
    requestAnimationFrame(() => {
      bottomBodyEl.querySelector('#vsc-term-input')?.focus();
    });
  }

  function findInFolder(dirRel = '') {
    state.layout.leftVisible = true;
    state.layout.activity = 'search';
    state.searchGlob = dirRel ? `${dirRel}/**` : '';
    applyLayout();
    renderPrimarySidebar();
    requestAnimationFrame(() => {
      const qEl = primaryEl.querySelector('#vsc-search-q');
      qEl?.focus();
      qEl?.select();
    });
  }

  async function revealInExplorer(relPath) {
    if (!relPath) return;
    const parts = String(relPath).split('/').filter(Boolean);
    let acc = '';
    for (let i = 0; i < parts.length - 1; i += 1) {
      acc = acc ? `${acc}/${parts[i]}` : parts[i];
      state.expandedDirs.add(acc);
      if (!state.treeCache.has(acc)) {
        await loadTreeDir(acc, 1);
      }
    }
    state.selectedTreePath = relPath;
    state.selectedTreeKind = 'file';
    state.layout.leftVisible = true;
    state.layout.activity = 'explorer';
    persistCurrentProject();
    applyLayout();
    renderPrimarySidebar();
    requestAnimationFrame(() => {
      const sel = primaryEl.querySelector('.vsc-tree-row.selected');
      sel?.scrollIntoView({ block: 'nearest' });
    });
  }

  function setTreeClipboard(mode, relPath, kind) {
    state.treeClipboard = { mode, path: relPath, kind };
    if (state.layout.activity === 'explorer') renderExplorerView();
    const label = mode === 'cut' ? '✂️ Cut' : '📋 Copied';
    window.toast?.(`${label}: ${relPath}`);
  }

  function remapOpenTabsAfterMove(oldRel, newRel) {
    const oldPrefix = `${oldRel}/`;
    const remapPath = (p) => {
      if (p === oldRel) return newRel;
      if (p.startsWith(oldPrefix)) return `${newRel}/${p.slice(oldPrefix.length)}`;
      return null;
    };
    for (const [key, buf] of Array.from(state.buffers.entries())) {
      if (buf.kind !== 'file' && buf.kind !== 'diff') continue;
      const nextPath = remapPath(buf.path);
      if (!nextPath) continue;
      const nextKey = `${buf.kind}:${nextPath}`;
      buf.key = nextKey;
      buf.path = nextPath;
      buf.title = buf.kind === 'diff' ? `${nextPath.split('/').pop()} (Diff)` : nextPath.split('/').pop();
      state.buffers.delete(key);
      state.buffers.set(nextKey, buf);
    }
    for (const g of state.ps.groups) {
      for (const t of g.tabs) {
        if (t.kind !== 'file' && t.kind !== 'diff') continue;
        const nextPath = remapPath(t.path);
        if (!nextPath) continue;
        const oldKey = t.key;
        const nextKey = `${t.kind}:${nextPath}`;
        t.key = nextKey;
        t.path = nextPath;
        t.title = t.kind === 'diff' ? `${nextPath.split('/').pop()} (Diff)` : nextPath.split('/').pop();
        if (g.activeKey === oldKey) g.activeKey = nextKey;
      }
    }
  }

  async function refreshTreeAfterMutation(targetDir = '') {
    if (targetDir) state.expandedDirs.add(targetDir);
    await loadTreeDir('', 2);
    for (const dirPath of Array.from(state.expandedDirs)) {
      await loadTreeDir(dirPath, 1);
    }
    persistCurrentProject();
    renderPrimarySidebar();
    refreshProjectMeta();
  }

  async function pasteIntoDir(destDir = '') {
    const clip = state.treeClipboard;
    if (!clip || !clip.path) return;
    if (clip.mode === 'copy') {
      const { data } = await wsApi(`/api/workspace/${encodeURIComponent(state.project)}/file/copy`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ old_path: clip.path, dest_dir: destDir }),
      });
      if (!data?.ok) {
        window.toast?.(`❌ ${data?.error || 'Paste failed'}`, 'var(--red)');
        return;
      }
      state.selectedTreePath = data.new_path;
      state.selectedTreeKind = data.kind || clip.kind;
      await refreshTreeAfterMutation(destDir);
      logOutput('workspace', `Copied ${clip.path} → ${data.new_path}`);
      window.toast?.(`📋 Pasted ${data.new_path}`);
      return;
    }

    // Cut -> Move via file/rename
    const baseName = clip.path.split('/').pop();
    const newRel = destDir ? `${destDir}/${baseName}` : baseName;
    if (newRel === clip.path) {
      state.treeClipboard = null;
      if (state.layout.activity === 'explorer') renderExplorerView();
      return;
    }
    const { data } = await wsApi(`/api/workspace/${encodeURIComponent(state.project)}/file/rename`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ old_path: clip.path, new_path: newRel }),
    });
    if (!data?.ok) {
      window.toast?.(`❌ ${data?.error || 'Move failed'}`, 'var(--red)');
      return;
    }
    remapOpenTabsAfterMove(clip.path, data.new_path);
    state.treeClipboard = null;
    state.selectedTreePath = data.new_path;
    state.selectedTreeKind = clip.kind;
    await refreshTreeAfterMutation(destDir);
    renderEditorsArea();
    logOutput('workspace', `Moved ${clip.path} → ${data.new_path}`);
    window.toast?.(`✂️ Moved to ${data.new_path}`);
  }

  async function duplicateEntry(relPath, kind) {
    const parentDir = relPath.includes('/') ? relPath.slice(0, relPath.lastIndexOf('/')) : '';
    const { data } = await wsApi(`/api/workspace/${encodeURIComponent(state.project)}/file/copy`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ old_path: relPath, dest_dir: parentDir }),
    });
    if (!data?.ok) {
      window.toast?.(`❌ ${data?.error || 'Duplicate failed'}`, 'var(--red)');
      return;
    }
    state.selectedTreePath = data.new_path;
    state.selectedTreeKind = data.kind || kind;
    await refreshTreeAfterMutation(parentDir);
    if (kind === 'file') {
      await openFileTab(data.new_path);
    }
    logOutput('workspace', `Duplicated ${relPath} → ${data.new_path}`);
    window.toast?.(`📄 Duplicated → ${data.new_path}`);
  }

  function openContextMenuAt(x, y, items) {
    ctxMenuEl.innerHTML = items.map((it, idx) => {
      if (it.sep) return '<div class="vsc-ctx-sep"></div>';
      const cls = ['vsc-ctx-item', it.danger ? 'danger' : '', it.disabled ? 'disabled' : ''].filter(Boolean).join(' ');
      const kbd = it.kbd ? `<span class="vsc-ctx-kbd">${esc(it.kbd)}</span>` : '';
      return `<button type="button" class="${cls}" data-ctx-idx="${idx}" ${it.disabled ? 'disabled' : ''}><span class="vsc-ctx-label">${esc(it.label)}</span>${kbd}</button>`;
    }).join('');

    ctxMenuEl.style.visibility = 'hidden';
    ctxMenuEl.style.left = '0px';
    ctxMenuEl.style.top = '0px';
    ctxMenuEl.classList.add('open');

    const menuW = ctxMenuEl.offsetWidth || 228;
    const menuH = ctxMenuEl.offsetHeight || 280;
    const left = Math.max(8, Math.min(x, window.innerWidth - menuW - 8));
    const top = Math.max(8, Math.min(y, window.innerHeight - menuH - 8));
    ctxMenuEl.style.left = `${left}px`;
    ctxMenuEl.style.top = `${top}px`;
    ctxMenuEl.style.visibility = 'visible';

    ctxMenuEl.querySelectorAll('[data-ctx-idx]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const item = items[Number(btn.dataset.ctxIdx)];
        if (!item || item.disabled) return;
        closeContextMenu();
        item.action?.();
      });
    });
  }

  function showTreeRootContextMenu(x, y) {
    const hasClip = Boolean(state.treeClipboard?.path);
    const items = [
      { label: 'New File...', action: () => promptCreateEntry('file', '') },
      { label: 'New Folder...', action: () => promptCreateEntry('folder', '') },
      { sep: true },
      { label: 'Paste', kbd: '⌘V', disabled: !hasClip, action: () => pasteIntoDir('') },
      { sep: true },
      { label: 'Find in Workspace...', kbd: '⇧⌘F', action: () => findInFolder('') },
      { label: 'Open in Integrated Terminal', action: () => openInIntegratedTerminal('') },
      { sep: true },
      {
        label: 'Refresh Explorer',
        action: async () => {
          await refreshTreeAfterMutation('');
        },
      },
      {
        label: 'Collapse Folders in Explorer',
        action: () => {
          state.expandedDirs.clear();
          persistCurrentProject();
          renderExplorerView();
        },
      },
    ];
    openContextMenuAt(x, y, items);
  }

  function showTreeContextMenu(x, y, relPath, kind) {
    const parentDir = kind === 'dir' ? relPath : (relPath.includes('/') ? relPath.slice(0, relPath.lastIndexOf('/')) : '');
    const hasClip = Boolean(state.treeClipboard?.path);
    const items = [];

    if (kind === 'file') {
      items.push({ label: 'Open', action: () => openFileTab(relPath) });
      items.push({ label: 'Open to the Side', action: () => openFileTab(relPath, { splitRight: true }) });
      items.push({ label: 'Add to Chat (@file)', action: () => mentionInChat(`@${relPath}`) });
      items.push({ sep: true });
      items.push({ label: 'New File...', action: () => promptCreateEntry('file', parentDir) });
      items.push({ label: 'New Folder...', action: () => promptCreateEntry('folder', parentDir) });
      items.push({ label: 'Open in Integrated Terminal', action: () => openInIntegratedTerminal(parentDir) });
    } else {
      items.push({ label: 'New File...', action: () => promptCreateEntry('file', relPath) });
      items.push({ label: 'New Folder...', action: () => promptCreateEntry('folder', relPath) });
      items.push({ label: 'Find in Folder...', kbd: '⇧⌥F', action: () => findInFolder(relPath) });
      items.push({ label: 'Open in Integrated Terminal', action: () => openInIntegratedTerminal(relPath) });
      items.push({ label: 'Add Folder to Chat (@dir)', action: () => mentionInChat(`@${relPath}/`) });
    }

    items.push({ sep: true });
    items.push({ label: 'Cut', kbd: '⌘X', action: () => setTreeClipboard('cut', relPath, kind) });
    items.push({ label: 'Copy', kbd: '⌘C', action: () => setTreeClipboard('copy', relPath, kind) });
    items.push({ label: 'Paste', kbd: '⌘V', disabled: !hasClip, action: () => pasteIntoDir(parentDir) });
    items.push({ label: 'Duplicate', action: () => duplicateEntry(relPath, kind) });

    items.push({ sep: true });
    items.push({ label: 'Copy Path', kbd: '⌥⌘C', action: () => copyTextToClipboard(fullAbsPath(relPath), 'Copied Path') });
    items.push({ label: 'Copy Relative Path', kbd: '⇧⌥⌘C', action: () => copyTextToClipboard(relPath, 'Copied Relative Path') });

    items.push({ sep: true });
    items.push({ label: 'Rename...', kbd: 'F2', action: () => promptRenameEntry(relPath) });
    items.push({ label: 'Delete', kbd: '⌘⌫', danger: true, action: () => promptDeleteEntry(relPath) });

    openContextMenuAt(x, y, items);
  }

  function showTabContextMenu(x, y, gIdx, tabKey) {
    const group = state.ps?.groups?.[gIdx];
    const tab = group?.tabs?.find((t) => t.key === tabKey);
    if (!tab) return;
    const tabIdx = group.tabs.findIndex((t) => t.key === tabKey);
    const isFileLike = tab.kind === 'file' || tab.kind === 'diff';
    const hasOthers = group.tabs.length > 1;
    const hasRight = tabIdx >= 0 && tabIdx < group.tabs.length - 1;

    const items = [
      { label: 'Close', action: () => closeTabInGroup(gIdx, tabKey) },
      {
        label: 'Close Others',
        disabled: !hasOthers,
        action: () => {
          const keys = group.tabs.map((t) => t.key).filter((k) => k !== tabKey);
          keys.forEach((k) => closeTabInGroup(gIdx, k));
        },
      },
      {
        label: 'Close to the Right',
        disabled: !hasRight,
        action: () => {
          const keys = group.tabs.slice(tabIdx + 1).map((t) => t.key);
          keys.forEach((k) => closeTabInGroup(gIdx, k));
        },
      },
      {
        label: 'Close All',
        action: () => {
          const keys = group.tabs.map((t) => t.key);
          keys.forEach((k) => closeTabInGroup(gIdx, k));
        },
      },
    ];

    if (isFileLike) {
      items.push({ sep: true });
      items.push({ label: 'Copy Path', kbd: '⌥⌘C', action: () => copyTextToClipboard(fullAbsPath(tab.path), 'Copied Path') });
      items.push({ label: 'Copy Relative Path', kbd: '⇧⌥⌘C', action: () => copyTextToClipboard(tab.path, 'Copied Relative Path') });
      items.push({ label: 'Add to Chat (@file)', action: () => mentionInChat(`@${tab.path}`) });
      items.push({ sep: true });
      items.push({
        label: 'Split Right',
        kbd: '⌘\\',
        action: () => {
          state.ps.activeGroup = gIdx;
          group.activeKey = tabKey;
          splitActiveEditorRight();
        },
      });
      items.push({ label: 'Reveal in Explorer View', action: () => revealInExplorer(tab.path) });
    }

    openContextMenuAt(x, y, items);
  }

  function closeContextMenu() {
    ctxMenuEl.classList.remove('open');
  }

  async function promptCreateEntry(kind, baseDir = '') {
    const prefix = baseDir ? `${baseDir}/` : '';
    const rel = window.prompt(kind === 'folder' ? 'New folder path:' : 'New file path:', prefix);
    if (!rel || !rel.trim()) return;
    const { data } = await wsApi(`/api/workspace/${encodeURIComponent(state.project)}/file/create`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: rel.trim(), kind }),
    });
    if (!data?.ok) {
      window.toast?.(`❌ ${data?.error || 'Create failed'}`, 'var(--red)');
      return;
    }
    if (baseDir) state.expandedDirs.add(baseDir);
    await loadTreeDir('', 2);
    if (baseDir) await loadTreeDir(baseDir, 1);
    renderExplorerView();
    if (kind === 'file') {
      await openFileTab(data.path);
    }
    logOutput('workspace', `Created ${kind}: ${data.path}`);
    refreshProjectMeta();
  }

  async function promptRenameEntry(oldRel) {
    const next = window.prompt('Rename / Move to:', oldRel);
    if (!next || !next.trim() || next.trim() === oldRel) return;
    const { data } = await wsApi(`/api/workspace/${encodeURIComponent(state.project)}/file/rename`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ old_path: oldRel, new_path: next.trim() }),
    });
    if (!data?.ok) {
      window.toast?.(`❌ ${data?.error || 'Rename failed'}`, 'var(--red)');
      return;
    }
    remapOpenTabsAfterMove(oldRel, data.new_path);
    if (state.selectedTreePath === oldRel) state.selectedTreePath = data.new_path;
    persistCurrentProject();
    await refreshTreeAfterMutation('');
    renderEditorsArea();
    logOutput('workspace', `Renamed ${oldRel} → ${data.new_path}`);
  }

  async function promptDeleteEntry(relPath) {
    if (!window.confirm(`Xóa vĩnh viễn "${relPath}" khỏi project "${state.project}"?`)) return;
    const { data } = await wsApi(`/api/workspace/${encodeURIComponent(state.project)}/file/delete`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: relPath }),
    });
    if (!data?.ok) {
      window.toast?.(`❌ ${data?.error || 'Delete failed'}`, 'var(--red)');
      return;
    }
    closeTabEverywhere(`file:${relPath}`, { force: true });
    if (state.treeClipboard?.path === relPath) state.treeClipboard = null;
    if (state.selectedTreePath === relPath) state.selectedTreePath = '';
    await refreshTreeAfterMutation('');
    logOutput('workspace', `Deleted: ${relPath}`);
  }

  // Search View
  let _searchDebounce = null;
  let _searchToken = 0;

  function renderSearchResultsOnly() {
    const countEl = primaryBodyEl.querySelector('#vsc-search-count');
    if (countEl) {
      countEl.textContent = state.searchResults.length ? `${state.searchResults.length} in ${state.searchFilesCount} files` : '';
    }
    const caseBtn = primaryBodyEl.querySelector('#vsc-search-case');
    if (caseBtn) caseBtn.classList.toggle('active', Boolean(state.searchCase));
    const regexBtn = primaryBodyEl.querySelector('#vsc-search-regex');
    if (regexBtn) regexBtn.classList.toggle('active', Boolean(state.searchRegex));

    const listEl = primaryBodyEl.querySelector('#vsc-search-results');
    if (!listEl) return;
    if (state.searchLoading) {
      listEl.innerHTML = '<div style="padding:10px;color:var(--vsc-text-muted);font-size:12px">Searching...</div>';
      return;
    }
    if (!state.searchQuery) {
      listEl.innerHTML = '<div style="padding:8px 2px;color:var(--vsc-text-muted);font-size:12px">Type to search across all files in this project.</div>';
      return;
    }
    const grouped = new Map();
    for (const hit of state.searchResults) {
      if (!grouped.has(hit.path)) grouped.set(hit.path, []);
      grouped.get(hit.path).push(hit);
    }
    if (!grouped.size) {
      listEl.innerHTML = '<div style="padding:8px 2px;color:var(--vsc-text-muted);font-size:12px">No results found.</div>';
      return;
    }
    listEl.innerHTML = Array.from(grouped.entries()).map(([fpath, hits]) => `
      <div class="vsc-search-file-head" title="${esc(fpath)}">
        <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(fpath)}</span>
        <span class="vsc-panel-badge">${hits.length}</span>
      </div>
      ${hits.map((h) => `
        <div class="vsc-search-hit" data-hit-path="${esc(h.path)}" data-hit-line="${h.line}" title="${esc(h.path)}:${h.line}">
          <span style="color:var(--vsc-line-num);margin-right:6px">${h.line}:</span>${esc(h.text.trim())}
        </div>
      `).join('')}
    `).join('');
    listEl.querySelectorAll('[data-hit-path]').forEach((el) => {
      el.addEventListener('click', () => openFileTab(el.dataset.hitPath, { line: Number(el.dataset.hitLine) }));
    });
  }

  function renderSearchView() {
    primaryBodyEl.innerHTML = `
      <div class="vsc-pane-titlebar">
        <span>Search</span>
        <span id="vsc-search-count" style="font-size:10px;color:var(--vsc-text-muted);text-transform:none"></span>
      </div>
      <div class="vsc-sidebar-pad">
        <div class="vsc-input-row">
          <input type="text" class="vsc-input" id="vsc-search-q" value="${esc(state.searchQuery)}" placeholder="Search in ${esc(state.project)}...">
          <button type="button" class="vsc-toggle-pill ${state.searchCase ? 'active' : ''}" id="vsc-search-case" title="Match Case">Aa</button>
          <button type="button" class="vsc-toggle-pill ${state.searchRegex ? 'active' : ''}" id="vsc-search-regex" title="Use Regular Expression">.*</button>
        </div>
        <div class="vsc-input-row">
          <input type="text" class="vsc-input" id="vsc-search-glob" value="${esc(state.searchGlob)}" placeholder="files to include (e.g. *.ts, *.py)">
        </div>
        <div class="vsc-scroll-list" id="vsc-search-results"></div>
      </div>
    `;
    renderSearchResultsOnly();

    const qEl = primaryEl.querySelector('#vsc-search-q');
    const globEl = primaryEl.querySelector('#vsc-search-glob');
    const runSearch = async () => {
      const myToken = ++_searchToken;
      const myProject = state.project;
      if (!state.searchQuery.trim() || !myProject) {
        state.searchLoading = false;
        state.searchResults = [];
        state.searchFilesCount = 0;
        if (state.layout.activity === 'search') renderSearchResultsOnly();
        return;
      }
      state.searchLoading = true;
      renderSearchResultsOnly();
      const url = `/api/workspace/${encodeURIComponent(myProject)}/search?q=${encodeURIComponent(state.searchQuery)}&case=${state.searchCase ? 1 : 0}&regex=${state.searchRegex ? 1 : 0}&glob=${encodeURIComponent(state.searchGlob)}`;
      const { data } = await wsApi(url).catch(() => ({ data: null }));
      if (state.disposed || myToken !== _searchToken || myProject !== state.project) return;
      state.searchLoading = false;
      state.searchResults = data?.ok ? (data.matches || []) : [];
      state.searchFilesCount = data?.ok ? (data.files_matched || 0) : 0;
      if (state.layout.activity === 'search') renderSearchResultsOnly();
    };

    const scheduleSearch = () => {
      clearTimeout(_searchDebounce);
    clearTimeout(_resizeTimer);
      _searchDebounce = setTimeout(runSearch, 240);
    };

    qEl?.addEventListener('input', () => { state.searchQuery = qEl.value; scheduleSearch(); });
    qEl?.addEventListener('keydown', (e) => { if (e.key === 'Enter') { clearTimeout(_searchDebounce); runSearch(); } });
    globEl?.addEventListener('input', () => { state.searchGlob = globEl.value; scheduleSearch(); });
    primaryEl.querySelector('#vsc-search-case')?.addEventListener('click', () => { state.searchCase = !state.searchCase; renderSearchResultsOnly(); runSearch(); });
    primaryEl.querySelector('#vsc-search-regex')?.addEventListener('click', () => { state.searchRegex = !state.searchRegex; renderSearchResultsOnly(); runSearch(); });
  }

  // Source Control View
  function renderGitView() {
    const g = state.git;
    primaryBodyEl.innerHTML = `
      <div class="vsc-pane-titlebar">
        <span>Source Control</span>
        <div class="vsc-pane-actions">
          <button type="button" class="vsc-icon-btn" id="vsc-git-refresh" title="Refresh Git Status">${SVG.refresh}</button>
        </div>
      </div>
      <div class="vsc-sidebar-pad">
        ${!g.is_git ? '<div style="color:var(--vsc-text-muted);font-size:12px">This project is not a git repository.</div>' : `
          <div style="display:flex;align-items:center;justify-content:space-between;padding:4px 6px;border-radius:4px;background:var(--vsc-input-bg);font-size:12px">
            <span class="mono" style="color:var(--vsc-accent-bright)">⎇ ${esc(g.branch || 'HEAD')}</span>
            <span class="mono" style="font-size:10.5px;color:var(--vsc-text-muted)">↑${g.ahead} ↓${g.behind}</span>
          </div>
          <div style="font-size:11px;font-weight:700;text-transform:uppercase;color:var(--vsc-text-muted);margin-top:4px">Changes (${(g.changes || []).length})</div>
          <div class="vsc-scroll-list">
            ${(g.changes || []).length ? g.changes.map((c) => `
              <button type="button" class="vsc-list-item" data-git-diff="${esc(c.path)}" title="View Diff: ${esc(c.path)}">
                <span class="vsc-tree-name">${esc(c.path.split('/').pop())} <span style="font-size:10.5px;color:var(--vsc-text-muted)">${esc(c.path.includes('/') ? c.path.slice(0, c.path.lastIndexOf('/')) : '')}</span></span>
                <span class="vsc-git-badge ${esc(c.code)}">${esc(c.code)}</span>
              </button>
            `).join('') : '<div style="color:var(--vsc-text-muted);font-size:12px;padding:4px">Working tree clean ✓</div>'}
            <div style="font-size:11px;font-weight:700;text-transform:uppercase;color:var(--vsc-text-muted);margin-top:12px;margin-bottom:4px">Recent Commits</div>
            ${(g.commits || []).slice(0, 12).map((c) => `
              <div class="vsc-timeline-item">
                <div class="vsc-timeline-subj">${esc(c.subject)}</div>
                <div class="vsc-timeline-meta"><span class="mono">${esc(c.hash)}</span><span>${esc(c.relative)}</span></div>
              </div>
            `).join('')}
          </div>
        `}
      </div>
    `;
    primaryEl.querySelector('#vsc-git-refresh')?.addEventListener('click', () => refreshProjectMeta());
    primaryEl.querySelectorAll('[data-git-diff]').forEach((btn) => {
      btn.addEventListener('click', () => openDiffTab(btn.dataset.gitDiff));
    });
  }

  // Runs & Features View
  function renderRunsSidebarView() {
    primaryBodyEl.innerHTML = `
      <div class="vsc-pane-titlebar">
        <span>Runs &amp; Features</span>
        <div class="vsc-pane-actions">
          <button type="button" class="vsc-icon-btn" id="vsc-runs-refresh" title="Refresh">${SVG.refresh}</button>
        </div>
      </div>
      <div class="vsc-sidebar-pad">
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          <button type="button" class="vsc-tb-chip" id="vsc-open-featmap">🗺️ Feature Map ↗</button>
          <button type="button" class="vsc-tb-chip" id="vsc-open-policy">⚙️ Policy ↗</button>
        </div>
        <div style="font-size:11px;font-weight:700;text-transform:uppercase;color:var(--vsc-text-muted);margin-top:4px">Control Plane Runs (${state.runs.length})</div>
        <div class="vsc-scroll-list">
          ${state.runs.length ? state.runs.map((r) => `
            <div class="vsc-timeline-item">
              <div class="vsc-timeline-subj mono" style="font-size:11px">${esc(r.id)}</div>
              <div class="vsc-timeline-meta">
                <span>${esc(r.adapter_id || 'auto')} · ${esc(r.execution_status || '')}</span>
                <span style="display:inline-flex;gap:4px">
                  <button type="button" class="vsc-toggle-pill" data-sb-replay="${esc(r.id)}">🔎</button>
                  <button type="button" class="vsc-toggle-pill" data-sb-diff="${esc(r.id)}">🔀</button>
                </span>
              </div>
            </div>
          `).join('') : '<div style="color:var(--vsc-text-muted);font-size:12px">No Control Plane runs yet.</div>'}
        </div>
      </div>
    `;
    primaryEl.querySelector('#vsc-runs-refresh')?.addEventListener('click', () => refreshProjectMeta());
    primaryEl.querySelector('#vsc-open-featmap')?.addEventListener('click', () => {
      if (!state.project) return;
      if (typeof window.navigateTo === 'function') window.navigateTo('project', { project: state.project, tab: 'feature-map' });
      else window.openProjectWorkspace?.(state.project, 'feature-map');
    });
    primaryEl.querySelector('#vsc-open-policy')?.addEventListener('click', () => {
      if (!state.project) return;
      if (typeof window.navigateTo === 'function') window.navigateTo('project', { project: state.project, tab: 'governance' });
      else window.openProjectWorkspace?.(state.project, 'governance');
    });
    primaryEl.querySelectorAll('[data-sb-replay]').forEach((b) => b.addEventListener('click', () => window.sfControlPlane?.openReplayModal(b.dataset.sbReplay)));
    primaryEl.querySelectorAll('[data-sb-diff]').forEach((b) => b.addEventListener('click', () => window.sfDiffApproval?.openDiffApprovalModal(b.dataset.sbDiff, () => refreshProjectMeta())));
  }

  // Projects Workspace Switcher View
  function renderProjectsSidebarView() {
    const q = state.projectFilter.trim().toLowerCase();
    const filtered = state.projects.filter((p) =>
      !q || p.name.toLowerCase().includes(q) || String(p.category || '').toLowerCase().includes(q)
    );
    const activeList = filtered.filter((p) => p.status === 'active');
    const otherList = filtered.filter((p) => p.status !== 'active');

    const renderProjRow = (p) => `
      <button type="button" class="vsc-list-item ${p.name === state.project ? 'active' : ''}" data-switch-proj="${esc(p.name)}" title="${esc(p.description || p.path)}">
        <span class="vsc-proj-dot ${esc(p.status || 'active')}"></span>
        <span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">
          <strong>${esc(p.name)}</strong>
          <div style="font-size:10.5px;color:var(--vsc-text-muted)">${esc(p.category || '')}${p.git_branch ? ` · ⎇ ${esc(p.git_branch)}` : ''}</div>
        </span>
        ${p.name === state.project ? '<span style="font-size:11px;color:var(--vsc-accent-bright)">✓</span>' : ''}
      </button>
    `;

    primaryBodyEl.innerHTML = `
      <div class="vsc-pane-titlebar">
        <span>Projects (${state.projects.length})</span>
      </div>
      <div class="vsc-sidebar-pad">
        <div class="vsc-input-row">
          <input type="text" class="vsc-input" id="vsc-proj-filter" value="${esc(state.projectFilter)}" placeholder="Filter projects...">
        </div>
        <div class="vsc-scroll-list">
          ${activeList.length ? `<div style="font-size:10.5px;font-weight:700;text-transform:uppercase;color:var(--vsc-text-muted);padding:4px 6px">Active (${activeList.length})</div>${activeList.map(renderProjRow).join('')}` : ''}
          ${otherList.length ? `<div style="font-size:10.5px;font-weight:700;text-transform:uppercase;color:var(--vsc-text-muted);padding:8px 6px 4px">Other (${otherList.length})</div>${otherList.map(renderProjRow).join('')}` : ''}
        </div>
      </div>
    `;
    const fEl = primaryEl.querySelector('#vsc-proj-filter');
    fEl?.addEventListener('input', () => { state.projectFilter = fEl.value; renderProjectsSidebarView(); });
    primaryEl.querySelectorAll('[data-switch-proj]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const target = btn.dataset.switchProj;
        if (target && target !== state.project) {
          state.layout.activity = 'explorer';
          applyLayout();
          switchProject(target);
        }
      });
    });
  }

  // ── Editor Tabs, Buffers, Split Groups & Minimap ─────────────

  async function hydrateTabBuffer(tab) {
    if (!tab || state.buffers.has(tab.key)) return state.buffers.get(tab?.key) || null;
    if (tab.kind === 'browser') {
      const buf = {
        key: tab.key,
        kind: 'browser',
        path: tab.path || 'browser:preview',
        title: tab.title || 'Browser Preview',
        url: tab.url || '',
        language: 'browser',
        dirty: false,
        cursorLine: 1,
        cursorCol: 1,
      };
      state.buffers.set(tab.key, buf);
      return buf;
    }
    if (tab.kind === 'diff') {
      const { data } = await wsApi(`/api/workspace/${encodeURIComponent(state.project)}/git/diff?path=${encodeURIComponent(tab.path)}`);
      if (!data?.ok) return null;
      const buf = {
        key: tab.key,
        kind: 'diff',
        path: tab.path,
        title: `${tab.path.split('/').pop()} (Diff)`,
        diffText: data.diff || '(No diff)',
        language: 'diff',
        dirty: false,
        cursorLine: 1,
        cursorCol: 1,
      };
      state.buffers.set(tab.key, buf);
      return buf;
    }

    const { data } = await wsApi(`/api/workspace/${encodeURIComponent(state.project)}/file?path=${encodeURIComponent(tab.path)}`);
    if (!data?.ok) {
      tab._lastError = data?.error || '';
      return null;
    }
    const buf = {
      key: tab.key,
      kind: 'file',
      path: data.path,
      title: data.name || tab.path.split('/').pop(),
      content: data.content || '',
      savedContent: data.content || '',
      mtime_ms: data.mtime_ms || 0,
      language: data.language || 'plaintext',
      eol: data.eol || 'LF',
      encoding: data.encoding || 'UTF-8',
      binary: Boolean(data.binary),
      readonly: Boolean(data.readonly),
      message: data.message || '',
      dirty: false,
      cursorLine: 1,
      cursorCol: 1,
      scrollTop: 0,
      mdPreview: Boolean(tab.mdPreview),
    };
    state.buffers.set(tab.key, buf);
    return buf;
  }

  async function openFileTab(relPath, { line = null, splitRight = false, groupIdx = null, recordHistory = true } = {}) {
    if (!state.project || !relPath) return;
    const cleanPath = String(relPath).replace(/^\/+/, '');
    const key = `file:${cleanPath}`;
    const prevBuf = activeBuffer();
    if (recordHistory && prevBuf && prevBuf.key !== key) {
      state.navBack.push({ key: prevBuf.key, kind: prevBuf.kind, path: prevBuf.path, line: prevBuf.cursorLine || 1 });
      if (state.navBack.length > 40) state.navBack.shift();
      state.navForward = [];
    }

    const tabMeta = { key, kind: 'file', path: cleanPath, title: cleanPath.split('/').pop(), mdPreview: false };
    const buf = await hydrateTabBuffer(tabMeta);
    if (!buf) {
      const reason = tabMeta._lastError ? ` (${tabMeta._lastError})` : '';
      window.toast?.(`⚠️ Không thể mở file: ${cleanPath}${reason}`, 'var(--yellow)');
      return;
    }

    let gIdx = groupIdx != null ? groupIdx : state.ps.activeGroup;
    if (splitRight) {
      if (state.ps.groups.length < 2) {
        state.ps.groups.push({ tabs: [], activeKey: null });
      }
      gIdx = 1;
    }
    gIdx = Math.max(0, Math.min(state.ps.groups.length - 1, gIdx));
    const group = state.ps.groups[gIdx];
    if (!group.tabs.some((t) => t.key === key)) {
      group.tabs.push(tabMeta);
    }
    group.activeKey = key;
    state.ps.activeGroup = gIdx;
    state.selectedTreePath = cleanPath;

    // Update recent files
    state.ps.recentFiles = [cleanPath, ...(state.ps.recentFiles || []).filter((f) => f !== cleanPath)].slice(0, 14);
    persistCurrentProject();

    if (line && line > 0) {
      buf.cursorLine = line;
      buf.cursorCol = 1;
    }

    renderEditorsArea();
    if (line && line > 0) {
      requestAnimationFrame(() => jumpToLineInActiveEditor(line));
    }
    updateStatusBar();
    if (state.layout.activity === 'explorer') {
      renderExplorerOutline();
      if (state.layout.timelineOpen) loadFileTimeline(cleanPath);
    }
  }

  async function openBrowserTab({ url = '', splitRight = false, groupIdx = null } = {}) {
    if (!state.ps) return;
    const key = 'browser:preview';
    const tabMeta = { key, kind: 'browser', path: 'browser:preview', title: 'Browser Preview', url: url || '' };
    await hydrateTabBuffer(tabMeta);

    // If already open in some group and not requesting explicit split, focus that group
    if (!splitRight && groupIdx == null) {
      const existingGIdx = state.ps.groups.findIndex((g) => g.tabs.some((t) => t.key === key));
      if (existingGIdx >= 0) {
        state.ps.activeGroup = existingGIdx;
        state.ps.groups[existingGIdx].activeKey = key;
        persistCurrentProject();
        renderEditorsArea();
        updateStatusBar();
        if (url) state.browserInstances.get(key)?.ctrl?.openUrl(url);
        return;
      }
    }

    let gIdx = groupIdx != null ? groupIdx : state.ps.activeGroup;
    if (splitRight) {
      if (state.ps.groups.length < 2) {
        state.ps.groups.push({ tabs: [], activeKey: null });
      }
      gIdx = 1;
    }
    gIdx = Math.max(0, Math.min(state.ps.groups.length - 1, gIdx));
    const group = state.ps.groups[gIdx];
    if (!group.tabs.some((t) => t.key === key)) {
      group.tabs.push(tabMeta);
    }
    group.activeKey = key;
    state.ps.activeGroup = gIdx;
    persistCurrentProject();
    renderEditorsArea();
    updateStatusBar();
    if (url) {
      requestAnimationFrame(() => state.browserInstances.get(key)?.ctrl?.openUrl(url));
    }
  }

  async function openDiffTab(relPath) {
    if (!state.project || !relPath) return;
    const key = `diff:${relPath}`;
    state.buffers.delete(key); // always fetch fresh diff
    const tabMeta = { key, kind: 'diff', path: relPath, title: `${relPath.split('/').pop()} (Diff)`, mdPreview: false };
    const buf = await hydrateTabBuffer(tabMeta);
    if (!buf) {
      window.toast?.(`⚠️ Không thể tải diff cho ${relPath}`, 'var(--yellow)');
      return;
    }
    const group = activeGroupObj();
    if (!group.tabs.some((t) => t.key === key)) {
      group.tabs.push(tabMeta);
    }
    group.activeKey = key;
    persistCurrentProject();
    renderEditorsArea();
    updateStatusBar();
  }

  async function saveBuffer(buf, { force = false } = {}) {
    if (!buf || buf.kind !== 'file' || buf.readonly || buf.binary) return;
    const { status, data } = await wsApi(`/api/workspace/${encodeURIComponent(state.project)}/file/save`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        path: buf.path,
        content: buf.content,
        expected_mtime_ms: force ? null : (buf.mtime_ms || null),
      }),
    });
    if (status === 409 && data?.conflict) {
      if (window.confirm(`File "${buf.path}" đã thay đổi ngoài workspace. Ghi đè lên disk?`)) {
        return saveBuffer(buf, { force: true });
      }
      return;
    }
    if (!data?.ok) {
      window.toast?.(`❌ Save failed: ${data?.error || 'error'}`, 'var(--red)');
      return;
    }
    buf.savedContent = buf.content;
    buf.mtime_ms = data.mtime_ms || Date.now();
    buf.dirty = false;
    renderTabDirtyState(buf.key, false);
    window.toast?.(`💾 Saved ${buf.path}`);
    logOutput('workspace', `Saved ${buf.path} (${data.size} bytes)`);
    refreshProjectMeta();
  }

  function renderTabDirtyState(key, isDirty) {
    editorsAreaEl.querySelectorAll(`.vsc-tab[data-tab-key="${CSS.escape(key)}"]`).forEach((tabEl) => {
      tabEl.classList.toggle('dirty', isDirty);
    });
  }

  function closeTabInGroup(gIdx, key, { force = false } = {}) {
    const group = state.ps.groups[gIdx];
    if (!group) return;
    const buf = state.buffers.get(key);
    const usedElsewhere = state.ps.groups.some((g, i) => i !== gIdx && g.tabs.some((t) => t.key === key));
    if (!force && buf?.dirty && !usedElsewhere) {
      if (!window.confirm(`"${buf.path}" chưa được lưu. Đóng tab và bỏ thay đổi?`)) return;
    }
    const idx = group.tabs.findIndex((t) => t.key === key);
    if (idx >= 0) group.tabs.splice(idx, 1);
    if (group.activeKey === key) {
      group.activeKey = group.tabs[Math.min(idx, group.tabs.length - 1)]?.key || null;
    }
    if (!usedElsewhere) {
      if (buf?.kind === 'browser') {
        const inst = state.browserInstances.get(key);
        if (inst) {
          try { inst.ctrl?.destroy({ stopChrome: true }); } catch (_) {}
          try { inst.hostEl?.remove(); } catch (_) {}
          state.browserInstances.delete(key);
        }
      }
      state.buffers.delete(key);
    }
    // Collapse empty secondary split group automatically
    if (state.ps.groups.length > 1 && group.tabs.length === 0) {
      state.ps.groups.splice(gIdx, 1);
      state.ps.activeGroup = 0;
    }
    persistCurrentProject();
    renderEditorsArea();
    updateStatusBar();
    if (state.layout.activity === 'explorer') renderExplorerOutline();
  }

  function closeTabEverywhere(key, { force = false } = {}) {
    for (let i = state.ps.groups.length - 1; i >= 0; i -= 1) {
      if (state.ps.groups[i].tabs.some((t) => t.key === key)) {
        closeTabInGroup(i, key, { force });
      }
    }
  }

  function splitActiveEditorRight() {
    const buf = activeBuffer();
    if (!buf) return;
    if (buf.kind === 'browser' || buf.key === 'browser:preview') {
      window.toast?.('🌐 Browser Preview không thể nhân đôi sang 2 tab', 'var(--yellow)');
      return;
    }
    if (state.ps.groups.length < 2) {
      state.ps.groups.push({
        tabs: [{ key: buf.key, kind: buf.kind, path: buf.path, title: buf.title, mdPreview: Boolean(buf.mdPreview) }],
        activeKey: buf.key,
      });
      state.ps.activeGroup = 1;
    } else {
      const targetIdx = state.ps.activeGroup === 0 ? 1 : 0;
      const targetG = state.ps.groups[targetIdx];
      if (!targetG.tabs.some((t) => t.key === buf.key)) {
        targetG.tabs.push({ key: buf.key, kind: buf.kind, path: buf.path, title: buf.title, mdPreview: Boolean(buf.mdPreview) });
      }
      targetG.activeKey = buf.key;
      state.ps.activeGroup = targetIdx;
    }
    persistCurrentProject();
    renderEditorsArea();
  }

  function findActiveSymbolForLine(content, language, lineNo) {
    const syms = extractOutlineSymbols(content, language);
    let best = null;
    for (const s of syms) {
      if (s.line <= lineNo) best = s;
      else break;
    }
    return best;
  }

  function renderEditorsArea() {
    if (!state.ps) return;
    const groups = state.ps.groups;
    const isSplit = groups.length > 1;

    // Detach live browser hosts safely before rebuilding editor HTML
    for (const inst of state.browserInstances.values()) {
      if (inst.hostEl && inst.hostEl.parentNode) {
        inst.hostEl.remove();
      }
    }

    editorsAreaEl.innerHTML = groups.map((g, gIdx) => {
      const isFocused = gIdx === state.ps.activeGroup;
      const activeBuf = g.activeKey ? state.buffers.get(g.activeKey) : null;
      const styleWidth = isSplit
        ? (gIdx === 0 ? `flex:0 0 ${(state.layout.splitRatio * 100).toFixed(2)}%` : 'flex:1 1 auto')
        : 'flex:1 1 auto';

      const nameCounts = new Map();
      for (const t of g.tabs) {
        nameCounts.set(t.title, (nameCounts.get(t.title) || 0) + 1);
      }

      const tabsHtml = g.tabs.map((t) => {
        const b = state.buffers.get(t.key);
        const ic = t.kind === 'browser'
          ? { text: '🌐', color: 'var(--vsc-accent-bright)' }
          : fileIconInfo(t.path.split('/').pop(), 'file');
        const isActive = g.activeKey === t.key;
        const isDirty = Boolean(b?.dirty);
        const dupDir = t.kind !== 'browser' && (nameCounts.get(t.title) || 0) > 1 && t.path.includes('/')
          ? t.path.split('/').slice(-2, -1)[0]
          : '';
        return `
          <div class="vsc-tab ${isActive ? 'active' : ''} ${isDirty ? 'dirty' : ''}" data-gidx="${gIdx}" data-tab-key="${esc(t.key)}" draggable="true" title="${esc(b?.url || t.path)}">
            <span class="vsc-file-ic" style="color:${ic.color}">${esc(ic.text)}</span>
            <span class="vsc-tab-label">${esc(b?.title || t.title)}${dupDir ? `<span class="vsc-tab-dir">${esc(dupDir)}</span>` : ''}</span>
            <button type="button" class="vsc-tab-close" data-close-tab="${esc(t.key)}" data-close-gidx="${gIdx}" aria-label="Close ${esc(t.title)}">
              <span class="vsc-dirty-dot"></span>
              <span class="vsc-close-x">×</span>
            </button>
          </div>
        `;
      }).join('');

      let bodyHtml = '';
      let breadcrumbHtml = '';

      if (!activeBuf) {
        const recents = (state.ps.recentFiles || []).slice(0, 6);
        bodyHtml = `
          <div class="vsc-empty-editor">
            <div class="vsc-watermark">${SVG.vscodeMark}</div>
            <div class="vsc-shortcut-grid">
              <span class="vsc-shortcut-label">Show All Commands</span><span><span class="vsc-kbd">⇧⌘P</span></span>
              <span class="vsc-shortcut-label">Go to File / Switch Project</span><span><span class="vsc-kbd">⌘P</span></span>
              <span class="vsc-shortcut-label">Toggle Primary Sidebar</span><span><span class="vsc-kbd">⌘B</span></span>
              <span class="vsc-shortcut-label">Toggle Bottom Panel</span><span><span class="vsc-kbd">⌘J</span></span>
              <span class="vsc-shortcut-label">Toggle AI Chat Sidebar</span><span><span class="vsc-kbd">⌥⌘B</span></span>
              <span class="vsc-shortcut-label">Open Browser Preview</span><span><span class="vsc-kbd">⇧⌘U</span></span>
            </div>
            <div class="vsc-recent-links">
              <button type="button" class="vsc-tb-chip vsc-welcome-preview-btn" data-open-browser="1">🌐 Open Browser Preview (Test UI &amp; Comment)</button>
              ${recents.map((rp) => `<button type="button" class="vsc-tb-chip" data-open-recent="${esc(rp)}">📄 ${esc(rp)}</button>`).join('')}
            </div>
          </div>
        `;
      } else if (activeBuf.kind === 'browser') {
        breadcrumbHtml = '';
        bodyHtml = `
          <div class="vsc-editor-body vsc-bp-editor-body">
            <div class="vsc-bp-slot" data-browser-slot="${esc(activeBuf.key)}"></div>
          </div>
        `;
      } else {
        const segs = activeBuf.path.split('/');
        const activeSym = activeBuf.kind === 'file' && !activeBuf.binary
          ? findActiveSymbolForLine(activeBuf.content, activeBuf.language, activeBuf.cursorLine || 1)
          : null;
        breadcrumbHtml = `
          <div class="vsc-breadcrumbs">
            <div class="vsc-bc-trail">
              ${segs.map((seg, i) => `
                ${i > 0 ? '<span style="opacity:.5">›</span>' : ''}
                <span class="vsc-bc-seg ${i === segs.length - 1 ? 'current' : ''}">${esc(seg)}</span>
              `).join('')}
              ${activeSym ? `<span style="opacity:.5">›</span><span class="vsc-bc-seg current" style="color:var(--vsc-accent-bright)">${esc(activeSym.kind)} ${esc(activeSym.name)}</span>` : ''}
            </div>
            <span class="vsc-bc-mode">${activeBuf.kind === 'diff' ? 'Git Diff' : (activeBuf.mdPreview ? 'Markdown Preview' : 'Text Editor')}</span>
          </div>
        `;

        if (activeBuf.kind === 'diff') {
          const diffLines = String(activeBuf.diffText || '').split('\n');
          bodyHtml = `
            <div class="vsc-editor-body">
              <div class="vsc-diff-view">
                <div style="padding:6px 14px 10px;display:flex;justify-content:space-between;align-items:center;border-bottom:1px solid var(--vsc-border);margin-bottom:6px">
                  <span style="font-family:var(--vsc-ui);font-size:12px;color:var(--vsc-text-muted)">Working Tree Diff · <strong style="color:var(--vsc-text-bright)">${esc(activeBuf.path)}</strong></span>
                  <button type="button" class="vsc-tb-chip" data-open-from-diff="${esc(activeBuf.path)}">Open Editable File</button>
                </div>
                ${diffLines.map((dl) => {
                  const cls = dl.startsWith('+++') || dl.startsWith('---') || dl.startsWith('diff ') || dl.startsWith('index ')
                    ? 'meta'
                    : dl.startsWith('@@') ? 'hunk' : dl.startsWith('+') ? 'add' : dl.startsWith('-') ? 'del' : '';
                  return `<div class="vsc-diff-line ${cls}">${esc(dl)}</div>`;
                }).join('')}
              </div>
            </div>
          `;
        } else if (activeBuf.binary) {
          bodyHtml = `
            <div class="vsc-empty-editor">
              <div style="font-size:14px;color:var(--vsc-text-bright)">${esc(activeBuf.title)}</div>
              <div style="font-size:12px">${esc(activeBuf.message || 'Binary file preview not supported.')}</div>
            </div>
          `;
        } else if (activeBuf.mdPreview && activeBuf.language === 'markdown') {
          bodyHtml = `
            <div class="vsc-editor-body">
              <div class="vsc-md-preview">${renderMarkdown(activeBuf.content)}</div>
            </div>
          `;
        } else {
          const lines = activeBuf.content.split('\n');
          const lineCount = lines.length;
          const activeLn = Math.min(lineCount, Math.max(1, activeBuf.cursorLine || 1));
          const lineH = state.layout.fontSize * 1.55;
          const activeTop = 10 + (activeLn - 1) * lineH;
          const showFind = isFocused && state.findOpen;

          const gutterHtml = Array.from({ length: lineCount }, (_, i) =>
            `<div class="vsc-gutter-ln ${i + 1 === activeLn ? 'active' : ''}">${i + 1}</div>`
          ).join('');

          const highlighted = highlightCode(
            activeBuf.content,
            activeBuf.language,
            showFind ? state.findQuery : '',
            state.findCase,
            showFind ? state.findIdx : -1
          );

          bodyHtml = `
            <div class="vsc-editor-body">
              <div class="vsc-code-stage ${state.layout.wordWrap ? 'word-wrap' : ''}" data-code-stage="${gIdx}">
                <div class="vsc-gutter" data-gutter="${gIdx}">${gutterHtml}</div>
                <div class="vsc-code-viewport" data-viewport="${gIdx}">
                  <div class="vsc-code-inner">
                    <div class="vsc-active-line-bar" data-active-bar="${gIdx}" style="top:${activeTop}px"></div>
                    <pre class="vsc-code-highlight" data-hl="${gIdx}" aria-hidden="true">${highlighted}</pre>
                    <textarea class="vsc-code-textarea" data-ta="${gIdx}" spellcheck="false" autocomplete="off" autocorrect="off" autocapitalize="off" ${activeBuf.readonly ? 'readonly' : ''} aria-label="Editor ${esc(activeBuf.title)}">${esc(activeBuf.content)}</textarea>
                  </div>
                </div>
                <div class="vsc-minimap ${state.layout.minimap ? '' : 'hidden'}" data-minimap="${gIdx}">
                  <canvas data-minimap-canvas="${gIdx}"></canvas>
                  <div class="vsc-minimap-slider" data-minimap-slider="${gIdx}"></div>
                </div>
                ${showFind ? `
                  <div class="vsc-find-widget" id="vsc-find-widget">
                    <input type="text" id="vsc-find-input" value="${esc(state.findQuery)}" placeholder="Find in file...">
                    <button type="button" class="vsc-toggle-pill ${state.findCase ? 'active' : ''}" id="vsc-find-case" title="Match Case">Aa</button>
                    <span class="vsc-find-count" id="vsc-find-count">${state.findMatches.length ? `${state.findIdx + 1}/${state.findMatches.length}` : 'No results'}</span>
                    <button type="button" class="vsc-icon-btn" id="vsc-find-prev" title="Previous Match (⇧Enter)">${SVG.chevronUp}</button>
                    <button type="button" class="vsc-icon-btn" id="vsc-find-next" title="Next Match (Enter)">${SVG.chevronDown}</button>
                    <button type="button" class="vsc-icon-btn" id="vsc-find-close" title="Close (Esc)">${SVG.close}</button>
                  </div>
                ` : ''}
              </div>
            </div>
          `;
        }
      }

      const isMd = activeBuf?.kind === 'file' && activeBuf.language === 'markdown';
      return `
        <div class="vsc-editor-group ${isFocused ? 'focused' : ''}" data-editor-group="${gIdx}" style="${styleWidth}">
          <div class="vsc-tabbar">
            <div class="vsc-tabs-strip" data-tabs-strip="${gIdx}">${tabsHtml}</div>
            <div class="vsc-tab-actions">
              ${activeBuf ? `
                ${activeBuf.kind !== 'browser' ? `<button type="button" class="vsc-icon-btn" data-act-ask-ai="${gIdx}" title="Mention file / selection in AI Chat">${SVG.spark}</button>` : ''}
                ${isMd ? `<button type="button" class="vsc-icon-btn ${activeBuf.mdPreview ? 'active' : ''}" data-act-md-preview="${gIdx}" title="Toggle Markdown Preview">${SVG.preview}</button>` : ''}
                ${activeBuf.kind === 'file' && !activeBuf.readonly ? `<button type="button" class="vsc-icon-btn" data-act-save="${gIdx}" title="Save File (⌘S)">${SVG.save}</button>` : ''}
                ${activeBuf.kind !== 'browser' ? `<button type="button" class="vsc-icon-btn" data-act-split="${gIdx}" title="Split Editor Right (⌘\\)">${SVG.splitRight}</button>` : ''}
              ` : ''}
            </div>
          </div>
          ${breadcrumbHtml}
          ${bodyHtml}
        </div>
        ${isSplit && gIdx === 0 ? '<div class="vsc-sash-v" id="vsc-sash-split" role="separator" aria-orientation="vertical" title="Drag to resize split editor · Double-click for 50/50"></div>' : ''}
      `;
    }).join('');

    bindEditorEvents();
    mountBrowserSlots();
    requestAnimationFrame(() => redrawAllMinimaps());
  }

  function mountBrowserSlots() {
    editorsAreaEl.querySelectorAll('[data-browser-slot]').forEach((slotEl) => {
      const key = slotEl.dataset.browserSlot;
      if (!key) return;
      const buf = state.buffers.get(key);
      let inst = state.browserInstances.get(key);
      if (!inst) {
        const host = document.createElement('div');
        host.className = 'vsc-bp-host';
        slotEl.appendChild(host);
        const ctrl = mountWorkspaceBrowser(host, {
          projectSlug: state.project,
          initialUrl: buf?.url || '',
          onInsertToChat: (text, atts) => mentionInChat(text, atts),
          onSendToChat: (text, atts) => sendToChat(text, atts),
          onOpenFile: (fp, ln) => openSourceFromPreview(fp, ln),
          onTitleChange: (title) => {
            if (!buf) return;
            const shortTitle = title ? `Preview · ${title.slice(0, 22)}` : 'Browser Preview';
            buf.title = shortTitle;
            editorsAreaEl.querySelectorAll(`.vsc-tab[data-tab-key="${CSS.escape(key)}"] .vsc-tab-label`).forEach((lbl) => {
              lbl.textContent = shortTitle;
            });
          },
          onLog: (ch, msg) => logOutput(ch, msg),
        });
        inst = { hostEl: host, ctrl };
        state.browserInstances.set(key, inst);
      } else {
        slotEl.appendChild(inst.hostEl);
      }
    });
  }

  function bindEditorEvents() {
    // Split sash
    const splitSash = editorsAreaEl.querySelector('#vsc-sash-split');
    if (splitSash) {
      attachDragSash(splitSash, {
        orientation: 'v',
        onStart: (e) => ({ startX: e.clientX, totalW: editorsAreaEl.clientWidth || 1, startRatio: state.layout.splitRatio }),
        onMove: (e, ctx) => {
          const next = Math.max(0.2, Math.min(0.8, ctx.startRatio + (e.clientX - ctx.startX) / ctx.totalW));
          state.layout.splitRatio = next;
          const g0 = editorsAreaEl.querySelector('[data-editor-group="0"]');
          if (g0) g0.style.flex = `0 0 ${(next * 100).toFixed(2)}%`;
        },
        onEnd: () => {
          saveLayout(state.layout);
          redrawAllMinimaps();
        },
        onDoubleClick: () => {
          state.layout.splitRatio = 0.5;
          saveLayout(state.layout);
          renderEditorsArea();
        },
      });
    }

    // Group focus & Drag-to-Drop onto editor group
    editorsAreaEl.querySelectorAll('.vsc-editor-group').forEach((gEl) => {
      const gIdx = Number(gEl.dataset.editorGroup);
      gEl.addEventListener('mousedown', () => {
        if (state.ps.activeGroup !== gIdx) {
          state.ps.activeGroup = gIdx;
          editorsAreaEl.querySelectorAll('.vsc-editor-group').forEach((el) => {
            el.classList.toggle('focused', Number(el.dataset.editorGroup) === gIdx);
          });
          updateStatusBar();
          if (state.layout.activity === 'explorer') renderExplorerOutline();
        }
      });

      gEl.addEventListener('dragover', (e) => {
        const hasFile = e.dataTransfer?.types?.includes('application/x-vsc-file');
        const hasTab = e.dataTransfer?.types?.includes('application/x-vsc-tab');
        if (!hasFile && !hasTab) return;
        e.preventDefault();
        const rect = gEl.getBoundingClientRect();
        const isRightHalf = state.ps.groups.length === 1 && (e.clientX - rect.left) > rect.width * 0.58;
        gEl.classList.toggle('drop-right-active', isRightHalf);
      });
      gEl.addEventListener('dragleave', (e) => {
        if (!gEl.contains(e.relatedTarget)) gEl.classList.remove('drop-right-active');
      });
      gEl.addEventListener('drop', (e) => {
        const rect = gEl.getBoundingClientRect();
        const splitDrop = state.ps.groups.length === 1 && (e.clientX - rect.left) > rect.width * 0.58;
        gEl.classList.remove('drop-right-active');
        const droppedFile = e.dataTransfer?.getData('application/x-vsc-file');
        if (droppedFile) {
          e.preventDefault();
          openFileTab(droppedFile, { groupIdx: gIdx, splitRight: splitDrop });
          return;
        }
        const droppedTabRaw = e.dataTransfer?.getData('application/x-vsc-tab');
        if (droppedTabRaw) {
          e.preventDefault();
          try {
            const payload = JSON.parse(droppedTabRaw);
            moveTabAcrossGroups(payload.fromGroup, payload.key, splitDrop ? 1 : gIdx, splitDrop);
          } catch (_) {}
        }
      });
    });

    // Tab clicks, close, middle click, reorder drag
    editorsAreaEl.querySelectorAll('.vsc-tab').forEach((tabEl) => {
      const gIdx = Number(tabEl.dataset.gidx);
      const key = tabEl.dataset.tabKey;

      tabEl.addEventListener('click', (e) => {
        if (e.target.closest('.vsc-tab-close')) return;
        state.ps.activeGroup = gIdx;
        state.ps.groups[gIdx].activeKey = key;
        persistCurrentProject();
        renderEditorsArea();
        updateStatusBar();
        const buf = state.buffers.get(key);
        if (buf && state.layout.activity === 'explorer') {
          state.selectedTreePath = buf.path;
          renderExplorerView();
          if (state.layout.timelineOpen) loadFileTimeline(buf.path);
        }
      });

      tabEl.addEventListener('auxclick', (e) => {
        if (e.button === 1) {
          e.preventDefault();
          closeTabInGroup(gIdx, key);
        }
      });

      tabEl.addEventListener('contextmenu', (e) => {
        e.preventDefault();
        e.stopPropagation();
        showTabContextMenu(e.clientX, e.clientY, gIdx, key);
      });

      tabEl.addEventListener('dragstart', (e) => {
        e.dataTransfer.setData('application/x-vsc-tab', JSON.stringify({ fromGroup: gIdx, key }));
        e.dataTransfer.effectAllowed = 'move';
      });
      tabEl.addEventListener('dragover', (e) => {
        if (e.dataTransfer?.types?.includes('application/x-vsc-tab')) {
          e.preventDefault();
          tabEl.classList.add('drag-over');
        }
      });
      tabEl.addEventListener('dragleave', () => tabEl.classList.remove('drag-over'));
      tabEl.addEventListener('drop', (e) => {
        tabEl.classList.remove('drag-over');
        const raw = e.dataTransfer?.getData('application/x-vsc-tab');
        if (!raw) return;
        e.preventDefault();
        e.stopPropagation();
        try {
          const payload = JSON.parse(raw);
          reorderTabBefore(payload.fromGroup, payload.key, gIdx, key);
        } catch (_) {}
      });
    });

    editorsAreaEl.querySelectorAll('[data-close-tab]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        closeTabInGroup(Number(btn.dataset.closeGidx), btn.dataset.closeTab);
      });
    });

    // Tab Action Buttons
    editorsAreaEl.querySelectorAll('[data-act-save]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const g = state.ps.groups[Number(btn.dataset.actSave)];
        const b = g?.activeKey ? state.buffers.get(g.activeKey) : null;
        if (b) saveBuffer(b);
      });
    });
    editorsAreaEl.querySelectorAll('[data-act-split]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.ps.activeGroup = Number(btn.dataset.actSplit);
        splitActiveEditorRight();
      });
    });
    editorsAreaEl.querySelectorAll('[data-act-md-preview]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const gIdx = Number(btn.dataset.actMdPreview);
        const g = state.ps.groups[gIdx];
        const b = g?.activeKey ? state.buffers.get(g.activeKey) : null;
        if (!b) return;
        b.mdPreview = !b.mdPreview;
        const t = g.tabs.find((x) => x.key === b.key);
        if (t) t.mdPreview = b.mdPreview;
        persistCurrentProject();
        renderEditorsArea();
      });
    });
    editorsAreaEl.querySelectorAll('[data-act-ask-ai]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const gIdx = Number(btn.dataset.actAskAi);
        const g = state.ps.groups[gIdx];
        const b = g?.activeKey ? state.buffers.get(g.activeKey) : null;
        if (!b) return;
        const ta = editorsAreaEl.querySelector(`[data-ta="${gIdx}"]`);
        if (ta && ta.selectionStart !== ta.selectionEnd) {
          const sel = ta.value.slice(ta.selectionStart, ta.selectionEnd).slice(0, 1500);
          const startLine = ta.value.slice(0, ta.selectionStart).split('\n').length;
          const endLine = ta.value.slice(0, ta.selectionEnd).split('\n').length;
          mentionInChat(`@${b.path}:${startLine}-${endLine}\n\`\`\`${b.language || ''}\n${sel}\n\`\`\`\n`);
        } else {
          mentionInChat(`@${b.path}`);
        }
      });
    });

    // Recent files, Open Browser Preview & Open from diff buttons
    editorsAreaEl.querySelectorAll('[data-open-browser]').forEach((b) => {
      b.addEventListener('click', () => openBrowserTab());
    });
    editorsAreaEl.querySelectorAll('[data-open-recent]').forEach((b) => {
      b.addEventListener('click', () => openFileTab(b.dataset.openRecent));
    });
    editorsAreaEl.querySelectorAll('[data-open-from-diff]').forEach((b) => {
      b.addEventListener('click', () => openFileTab(b.dataset.openFromDiff));
    });

    // Code Textarea, Gutter sync, Cursor tracking & Minimap
    editorsAreaEl.querySelectorAll('[data-ta]').forEach((ta) => {
      const gIdx = Number(ta.dataset.ta);
      const group = state.ps.groups[gIdx];
      const buf = group?.activeKey ? state.buffers.get(group.activeKey) : null;
      if (!buf) return;

      const viewport = editorsAreaEl.querySelector(`[data-viewport="${gIdx}"]`);
      const gutter = editorsAreaEl.querySelector(`[data-gutter="${gIdx}"]`);
      const hlPre = editorsAreaEl.querySelector(`[data-hl="${gIdx}"]`);
      const activeBar = editorsAreaEl.querySelector(`[data-active-bar="${gIdx}"]`);

      // Assign exact value programmatically so HTML parser never strips leading newlines
      if (ta.value !== buf.content) {
        ta.value = buf.content;
      }

      if (viewport && buf.scrollTop) {
        viewport.scrollTop = buf.scrollTop;
        if (gutter) gutter.scrollTop = buf.scrollTop;
      }

      const syncCursor = () => {
        const pos = ta.selectionStart || 0;
        const before = ta.value.slice(0, pos);
        const linesBefore = before.split('\n');
        buf.cursorLine = linesBefore.length;
        buf.cursorCol = linesBefore[linesBefore.length - 1].length + 1;
        const lineH = state.layout.fontSize * 1.55;
        if (activeBar) activeBar.style.top = `${10 + (buf.cursorLine - 1) * lineH}px`;
        if (gutter) {
          gutter.querySelector('.vsc-gutter-ln.active')?.classList.remove('active');
          gutter.children[buf.cursorLine - 1]?.classList.add('active');
        }
        if (gIdx === state.ps.activeGroup) updateStatusBar();
      };

      let _hlTimer = null;
      let _hlRaf = 0;
      let _minimapTimer = null;
      let _scrollRaf = 0;

      const applyHighlightNow = () => {
        if (hlPre) {
          hlPre.innerHTML = highlightCode(
            buf.content,
            buf.language,
            (gIdx === state.ps.activeGroup && state.findOpen) ? state.findQuery : '',
            state.findCase,
            (gIdx === state.ps.activeGroup && state.findOpen) ? state.findIdx : -1
          );
        }
        // Mirror edit if same buffer open in split editor
        editorsAreaEl.querySelectorAll('[data-ta]').forEach((otherTa) => {
          const oIdx = Number(otherTa.dataset.ta);
          if (oIdx === gIdx) return;
          if (state.ps.groups[oIdx]?.activeKey === buf.key && otherTa.value !== buf.content) {
            otherTa.value = buf.content;
            const oHl = editorsAreaEl.querySelector(`[data-hl="${oIdx}"]`);
            if (oHl) oHl.innerHTML = highlightCode(buf.content, buf.language);
          }
        });
      };

      const patchGutterIncremental = (lineCount) => {
        if (!gutter) return;
        const cur = gutter.children.length;
        if (cur === lineCount) return;
        if (cur < lineCount) {
          const frag = document.createDocumentFragment();
          for (let i = cur + 1; i <= lineCount; i += 1) {
            const d = document.createElement('div');
            d.className = 'vsc-gutter-ln';
            d.textContent = String(i);
            frag.appendChild(d);
          }
          gutter.appendChild(frag);
        } else {
          while (gutter.children.length > lineCount) {
            gutter.lastElementChild?.remove();
          }
        }
      };

      const syncContent = () => {
        buf.content = ta.value;
        buf.dirty = buf.content !== buf.savedContent;
        renderTabDirtyState(buf.key, buf.dirty);
        // Fast newline count without allocating a full split array on every keystroke
        let lineCount = 1;
        for (let i = 0; i < buf.content.length; i += 1) {
          if (buf.content.charCodeAt(i) === 10) lineCount += 1;
        }
        patchGutterIncremental(lineCount);
        syncCursor();
        // Batch syntax highlighting (rAF for small files, 100ms debounce for large files > 30KB)
        if (_hlTimer) { clearTimeout(_hlTimer); _hlTimer = null; }
        if (_hlRaf) { cancelAnimationFrame(_hlRaf); _hlRaf = 0; }
        if (buf.content.length > 30000) {
          _hlTimer = setTimeout(() => { _hlTimer = null; applyHighlightNow(); }, 100);
        } else {
          _hlRaf = requestAnimationFrame(() => { _hlRaf = 0; applyHighlightNow(); });
        }
        // Debounce expensive canvas minimap redraw (avoids forced reflow on every keystroke)
        if (_minimapTimer) clearTimeout(_minimapTimer);
        _minimapTimer = setTimeout(() => { _minimapTimer = null; drawMinimapForGroup(gIdx); }, 150);
      };

      ta.addEventListener('input', syncContent);
      ta.addEventListener('click', syncCursor);
      ta.addEventListener('keyup', syncCursor);

      // Tab indentation & Cmd+S
      ta.addEventListener('keydown', (e) => {
        if (e.key === 'Tab' && !buf.readonly) {
          e.preventDefault();
          const start = ta.selectionStart;
          const end = ta.selectionEnd;
          const spaces = ' '.repeat(state.layout.tabSize || 2);
          ta.value = ta.value.slice(0, start) + spaces + ta.value.slice(end);
          ta.selectionStart = ta.selectionEnd = start + spaces.length;
          syncContent();
        }
      });

      viewport?.addEventListener('scroll', () => {
        buf.scrollTop = viewport.scrollTop;
        if (gutter) gutter.scrollTop = viewport.scrollTop;
        if (!_scrollRaf) {
          _scrollRaf = requestAnimationFrame(() => {
            _scrollRaf = 0;
            updateMinimapSlider(gIdx);
          });
        }
      }, { passive: true });

      // Minimap click / drag scrolling
      const minimapEl = editorsAreaEl.querySelector(`[data-minimap="${gIdx}"]`);
      if (minimapEl && viewport) {
        const scrollToMinimapY = (clientY) => {
          const rect = minimapEl.getBoundingClientRect();
          const ratio = Math.max(0, Math.min(1, (clientY - rect.top) / Math.max(1, rect.height)));
          viewport.scrollTop = ratio * Math.max(0, viewport.scrollHeight - viewport.clientHeight);
        };
        minimapEl.addEventListener('pointerdown', (e) => {
          e.preventDefault();
          minimapEl.setPointerCapture(e.pointerId);
          scrollToMinimapY(e.clientY);
          const onM = (ev) => scrollToMinimapY(ev.clientY);
          const onU = (ev) => {
            try { minimapEl.releasePointerCapture(ev.pointerId); } catch (_) {}
            minimapEl.removeEventListener('pointermove', onM);
            minimapEl.removeEventListener('pointerup', onU);
          };
          minimapEl.addEventListener('pointermove', onM);
          minimapEl.addEventListener('pointerup', onU);
        });
      }
    });

    // Find in File Widget bindings
    const findInput = editorsAreaEl.querySelector('#vsc-find-input');
    if (findInput) {
      const recomputeFind = () => {
        const buf = activeBuffer();
        state.findMatches = [];
        if (buf && state.findQuery) {
          const hay = state.findCase ? buf.content : buf.content.toLowerCase();
          const needle = state.findCase ? state.findQuery : state.findQuery.toLowerCase();
          let idx = 0;
          while (needle && (idx = hay.indexOf(needle, idx)) !== -1 && state.findMatches.length < 1000) {
            state.findMatches.push(idx);
            idx += needle.length;
          }
        }
        state.findIdx = state.findMatches.length ? Math.min(state.findIdx, state.findMatches.length - 1) : 0;
        const cntEl = editorsAreaEl.querySelector('#vsc-find-count');
        if (cntEl) cntEl.textContent = state.findMatches.length ? `${state.findIdx + 1}/${state.findMatches.length}` : 'No results';
        const hlPre = editorsAreaEl.querySelector(`[data-hl="${state.ps.activeGroup}"]`);
        if (hlPre && buf) {
          hlPre.innerHTML = highlightCode(buf.content, buf.language, state.findQuery, state.findCase, state.findIdx);
        }
      };

      const stepFind = (delta) => {
        if (!state.findMatches.length) return;
        state.findIdx = (state.findIdx + delta + state.findMatches.length) % state.findMatches.length;
        recomputeFind();
        const buf = activeBuffer();
        if (buf) {
          const offset = state.findMatches[state.findIdx];
          const line = buf.content.slice(0, offset).split('\n').length;
          jumpToLineInActiveEditor(line, { focusEditor: false });
        }
      };

      let _findDebounce = null;
      findInput.addEventListener('input', () => {
        state.findQuery = findInput.value;
        state.findIdx = 0;
        clearTimeout(_findDebounce);
        _findDebounce = setTimeout(recomputeFind, 100);
      });
      findInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); stepFind(e.shiftKey ? -1 : 1); }
        else if (e.key === 'Escape') { state.findOpen = false; renderEditorsArea(); }
      });
      editorsAreaEl.querySelector('#vsc-find-case')?.addEventListener('click', () => {
        state.findCase = !state.findCase;
        editorsAreaEl.querySelector('#vsc-find-case')?.classList.toggle('active', state.findCase);
        recomputeFind();
      });
      editorsAreaEl.querySelector('#vsc-find-prev')?.addEventListener('click', () => stepFind(-1));
      editorsAreaEl.querySelector('#vsc-find-next')?.addEventListener('click', () => stepFind(1));
      editorsAreaEl.querySelector('#vsc-find-close')?.addEventListener('click', () => { state.findOpen = false; renderEditorsArea(); });
      recomputeFind();
    }
  }

  function moveTabAcrossGroups(fromGroupIdx, key, toGroupIdx, createSplit = false) {
    if (createSplit && state.ps.groups.length < 2) {
      state.ps.groups.push({ tabs: [], activeKey: null });
      toGroupIdx = 1;
    }
    const src = state.ps.groups[fromGroupIdx];
    const dst = state.ps.groups[toGroupIdx];
    if (!src || !dst || fromGroupIdx === toGroupIdx) return;
    const idx = src.tabs.findIndex((t) => t.key === key);
    if (idx < 0) return;
    const [tabObj] = src.tabs.splice(idx, 1);
    if (!dst.tabs.some((t) => t.key === key)) {
      dst.tabs.push(tabObj);
    }
    dst.activeKey = key;
    if (src.activeKey === key) src.activeKey = src.tabs[0]?.key || null;
    state.ps.activeGroup = toGroupIdx;
    if (state.ps.groups.length > 1 && src.tabs.length === 0) {
      state.ps.groups.splice(fromGroupIdx, 1);
      state.ps.activeGroup = 0;
    }
    persistCurrentProject();
    renderEditorsArea();
  }

  function reorderTabBefore(fromGroupIdx, key, toGroupIdx, targetKey) {
    if (fromGroupIdx !== toGroupIdx) {
      moveTabAcrossGroups(fromGroupIdx, key, toGroupIdx, false);
      return;
    }
    const g = state.ps.groups[toGroupIdx];
    if (!g || key === targetKey) return;
    const srcIdx = g.tabs.findIndex((t) => t.key === key);
    const dstIdx = g.tabs.findIndex((t) => t.key === targetKey);
    if (srcIdx < 0 || dstIdx < 0) return;
    const [item] = g.tabs.splice(srcIdx, 1);
    g.tabs.splice(dstIdx, 0, item);
    persistCurrentProject();
    renderEditorsArea();
  }

  function jumpToLineInActiveEditor(lineNo, { focusEditor = true } = {}) {
    const gIdx = state.ps.activeGroup;
    const viewport = editorsAreaEl.querySelector(`[data-viewport="${gIdx}"]`);
    const ta = editorsAreaEl.querySelector(`[data-ta="${gIdx}"]`);
    const buf = activeBuffer();
    if (!viewport || !ta || !buf) return;
    const lines = buf.content.split('\n');
    const clamped = Math.max(1, Math.min(lines.length, Number(lineNo) || 1));
    let offset = 0;
    for (let i = 0; i < clamped - 1; i += 1) offset += lines[i].length + 1;
    buf.cursorLine = clamped;
    buf.cursorCol = 1;
    const lineH = state.layout.fontSize * 1.55;
    viewport.scrollTop = Math.max(0, (clamped - 5) * lineH);
    const activeBar = editorsAreaEl.querySelector(`[data-active-bar="${gIdx}"]`);
    if (activeBar) activeBar.style.top = `${10 + (clamped - 1) * lineH}px`;
    if (focusEditor) {
      ta.focus();
      ta.selectionStart = ta.selectionEnd = offset;
    }
    updateStatusBar();
  }

  function drawMinimapForGroup(gIdx) {
    if (!state.layout.minimap) return;
    const canvas = editorsAreaEl.querySelector(`[data-minimap-canvas="${gIdx}"]`);
    const wrap = editorsAreaEl.querySelector(`[data-minimap="${gIdx}"]`);
    const g = state.ps?.groups[gIdx];
    const buf = g?.activeKey ? state.buffers.get(g.activeKey) : null;
    if (!canvas || !wrap || !buf || buf.kind !== 'file' || buf.binary) return;

    const w = wrap.clientWidth || 82;
    const h = wrap.clientHeight || 200;
    if (w <= 0 || h <= 0) return;
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.floor(w * dpr);
    canvas.height = Math.floor(h * dpr);
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, w, h);

    const lines = buf.content.split('\n');
    const maxLines = Math.min(lines.length, Math.floor(h / 2.2));
    const step = lines.length > maxLines ? lines.length / maxLines : 1;
    const isLight = document.documentElement.dataset.theme === 'light';

    for (let row = 0; row < maxLines; row += 1) {
      const lineText = lines[Math.floor(row * step)] || '';
      const trimmed = lineText.trim();
      if (!trimmed) continue;
      const indent = Math.min(24, (lineText.length - lineText.trimStart().length) * 1.1);
      const len = Math.min(w - indent - 6, trimmed.length * 0.72);
      if (trimmed.startsWith('#') || trimmed.startsWith('//')) {
        ctx.fillStyle = isLight ? 'rgba(0,128,0,0.45)' : 'rgba(106,153,85,0.65)';
      } else if (/^(import|export|def|class|function|const|let)\b/.test(trimmed)) {
        ctx.fillStyle = isLight ? 'rgba(0,95,184,0.55)' : 'rgba(86,156,214,0.75)';
      } else {
        ctx.fillStyle = isLight ? 'rgba(60,60,60,0.32)' : 'rgba(204,204,204,0.38)';
      }
      ctx.fillRect(4 + indent, 4 + row * 2.1, Math.max(4, len), 1.3);
    }
    updateMinimapSlider(gIdx);
  }

  function updateMinimapSlider(gIdx) {
    const slider = editorsAreaEl.querySelector(`[data-minimap-slider="${gIdx}"]`);
    const wrap = editorsAreaEl.querySelector(`[data-minimap="${gIdx}"]`);
    const viewport = editorsAreaEl.querySelector(`[data-viewport="${gIdx}"]`);
    if (!slider || !wrap || !viewport) return;
    const mh = wrap.clientHeight || 1;
    const sh = Math.max(1, viewport.scrollHeight);
    const ch = viewport.clientHeight;
    const sliderH = Math.max(24, Math.min(mh, (ch / sh) * mh));
    const maxScroll = Math.max(1, sh - ch);
    const ratio = viewport.scrollTop / maxScroll;
    slider.style.height = `${sliderH}px`;
    slider.style.top = `${ratio * Math.max(0, mh - sliderH)}px`;
  }

  function redrawAllMinimaps() {
    if (!state.ps) return;
    state.ps.groups.forEach((_, idx) => drawMinimapForGroup(idx));
  }

  // ── Bottom Panel (Problems / Output / Debug Console / Terminal) ──

  function renderBottomPanelBody() {
    const tab = state.layout.bottomTab;
    const filt = state.panelFilter.trim().toLowerCase();

    if (tab === 'problems') {
      const probs = allProblemsList().filter((p) =>
        !filt || String(p.message || '').toLowerCase().includes(filt) || String(p.file || '').toLowerCase().includes(filt) || String(p.source || '').toLowerCase().includes(filt)
      );
      if (!probs.length) {
        panelBodyEl.innerHTML = '<div style="color:var(--vsc-text-muted);padding:4px 2px">No problems have been detected in the workspace.</div>';
        return;
      }
      panelBodyEl.innerHTML = probs.map((p) => {
        const sev = String(p.severity || 'warning').toLowerCase();
        const isErr = ['error', 'critical', 'high'].includes(sev);
        const ic = isErr ? '<span class="vsc-sev-err">⊗</span>' : '<span class="vsc-sev-warn">⚠</span>';
        return `
          <div class="vsc-problem-row" data-prob-file="${esc(p.file || '')}" data-prob-line="${p.line || 1}">
            ${ic}
            <span style="color:var(--vsc-text-bright)">${esc(p.message)}</span>
            <span class="mono" style="font-size:11px;color:var(--vsc-text-muted)">[${esc(p.source || 'diagnostic')}]</span>
            ${p.file ? `<span class="mono" style="margin-left:auto;font-size:11px;color:var(--vsc-accent-bright)">${esc(p.file)}:${p.line || 1}</span>` : ''}
          </div>
        `;
      }).join('');
      panelBodyEl.querySelectorAll('[data-prob-file]').forEach((row) => {
        row.addEventListener('click', () => {
          const fp = row.dataset.probFile;
          if (fp && fp.includes('.')) openFileTab(fp, { line: Number(row.dataset.probLine || 1) });
        });
      });
      return;
    }

    if (tab === 'output') {
      const logs = state.outputLogs.filter((l) => !filt || l.msg.toLowerCase().includes(filt) || l.channel.toLowerCase().includes(filt));
      panelBodyEl.innerHTML = `
        <div class="mono" style="font-size:11.5px;line-height:1.55">
          ${logs.length ? logs.map((l) => `<div><span style="color:var(--vsc-text-muted)">[${esc(l.ts)}] [${esc(l.channel)}]</span> ${esc(l.msg)}</div>`).join('') : '<div style="color:var(--vsc-text-muted)">Output channel empty.</div>'}
        </div>
      `;
      panelBodyEl.scrollTop = panelBodyEl.scrollHeight;
      return;
    }

    if (tab === 'debug') {
      panelBodyEl.innerHTML = `
        <div class="vsc-term-wrap">
          <div class="vsc-term-out" id="vsc-debug-out">
            ${state.debugLogs.length ? state.debugLogs.map((d) => `
              <div class="vsc-term-entry">
                <div style="color:var(--vsc-accent-bright)">› ${esc(d.expr)}</div>
                <div style="color:${d.isErr ? 'var(--vsc-err)' : 'var(--vsc-text)'}">${esc(d.res)}</div>
              </div>
            `).join('') : '<div style="color:var(--vsc-text-muted)">Debug Console · Type "project", "git", "tabs", or "overview" to inspect active workspace context.</div>'}
          </div>
          <div class="vsc-term-input-row">
            <span style="color:var(--vsc-accent-bright);font-weight:700">›</span>
            <input type="text" class="vsc-term-input" id="vsc-debug-input" placeholder="Inspect workspace (e.g. project, git, tabs, overview)...">
          </div>
        </div>
      `;
      const dIn = panelBodyEl.querySelector('#vsc-debug-input');
      dIn?.addEventListener('keydown', async (e) => {
        if (e.key !== 'Enter') return;
        const expr = dIn.value.trim();
        if (!expr) return;
        dIn.value = '';
        let out = '';
        let isErr = false;
        try {
          if (expr === 'project') out = JSON.stringify(currentProjectObj(), null, 2);
          else if (expr === 'git') out = JSON.stringify(state.git, null, 2);
          else if (expr === 'tabs') out = JSON.stringify(state.ps.groups, null, 2);
          else if (expr === 'overview') {
            const { data } = await wsApi(`/api/projects/${encodeURIComponent(state.project)}/overview`);
            out = JSON.stringify(data, null, 2).slice(0, 4000);
          } else {
            out = `Supported helpers: project | git | tabs | overview (Use Terminal tab for shell commands).`;
          }
        } catch (err) {
          out = String(err.message || err);
          isErr = true;
        }
        state.debugLogs.push({ expr, res: out, isErr });
        renderBottomPanelBody();
      });
      return;
    }

    // Integrated Project-Scoped Terminal
    const cwdDisplay = state.ps?.terminalCwd ? `${state.project}/${state.ps.terminalCwd}` : (state.project || '~');
    panelBodyEl.innerHTML = `
      <div class="vsc-term-wrap">
        <div class="vsc-term-quickbar">
          <span style="color:var(--vsc-text-muted);font-size:11px">zsh · ${esc(cwdDisplay)}</span>
          <button type="button" class="vsc-tb-chip" data-term-quick="git status -sb">git status</button>
          <button type="button" class="vsc-tb-chip" data-term-quick="ls -la">ls -la</button>
          <button type="button" class="vsc-tb-chip" data-term-quick="git log -n 5 --oneline">git log</button>
          <button type="button" class="vsc-tb-chip" data-term-quick="pwd">pwd</button>
        </div>
        <div class="vsc-term-out" id="vsc-term-out">
          ${state.terminalEntries.length ? state.terminalEntries.map((en) => `
            <div class="vsc-term-entry">
              <div class="vsc-term-cmd-line">
                <span class="vsc-term-prompt-tag">sever</span>:<span class="vsc-term-cwd-tag">${esc(en.cwdLabel)}</span>$ ${esc(en.cmd)}
                ${en.exitCode != null && en.exitCode !== 0 ? `<span style="color:var(--vsc-err);margin-left:8px">[exit ${en.exitCode}]</span>` : ''}
              </div>
              ${en.stdout ? `<div>${esc(en.stdout)}</div>` : ''}
              ${en.stderr ? `<div class="vsc-term-stderr">${esc(en.stderr)}</div>` : ''}
            </div>
          `).join('') : `<div style="color:var(--vsc-text-muted)">Integrated Terminal scoped to <strong>${esc(state.project)}</strong> (WD_BLACK env active). Type a command and press Enter.</div>`}
        </div>
        <div class="vsc-term-input-row">
          <span class="vsc-term-prompt-tag">sever</span>:<span class="vsc-term-cwd-tag">${esc(cwdDisplay)}</span>$
          <input type="text" class="vsc-term-input" id="vsc-term-input" placeholder="${state.terminalRunning ? 'Running...' : 'Enter shell command...'}" ${state.terminalRunning ? 'disabled' : ''}>
        </div>
      </div>
    `;

    const termOut = panelBodyEl.querySelector('#vsc-term-out');
    if (termOut) termOut.scrollTop = termOut.scrollHeight;

    panelBodyEl.querySelectorAll('[data-term-quick]').forEach((b) => {
      b.addEventListener('click', () => runTerminalCommand(b.dataset.termQuick));
    });

    const tIn = panelBodyEl.querySelector('#vsc-term-input');
    tIn?.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        const cmd = tIn.value.trim();
        if (cmd) runTerminalCommand(cmd);
      } else if (e.key === 'ArrowUp') {
        const hist = state.ps?.terminalHistory || [];
        if (!hist.length) return;
        e.preventDefault();
        state.terminalHistIdx = state.terminalHistIdx < 0 ? hist.length - 1 : Math.max(0, state.terminalHistIdx - 1);
        tIn.value = hist[state.terminalHistIdx] || '';
      } else if (e.key === 'ArrowDown') {
        const hist = state.ps?.terminalHistory || [];
        if (state.terminalHistIdx < 0) return;
        e.preventDefault();
        state.terminalHistIdx += 1;
        if (state.terminalHistIdx >= hist.length) {
          state.terminalHistIdx = -1;
          tIn.value = '';
        } else {
          tIn.value = hist[state.terminalHistIdx] || '';
        }
      }
    });
  }

  async function runTerminalCommand(cmd) {
    if (!state.project || state.terminalRunning) return;
    if (cmd === 'clear') {
      state.terminalEntries = [];
      renderBottomPanelBody();
      panelBodyEl.querySelector('#vsc-term-input')?.focus();
      return;
    }
    const token = state.loadToken;
    const proj = state.project;
    const cwdLabel = state.ps.terminalCwd ? `${proj}/${state.ps.terminalCwd}` : proj;
    state.ps.terminalHistory = [...(state.ps.terminalHistory || []).filter((h) => h !== cmd), cmd].slice(-50);
    state.terminalHistIdx = -1;
    persistCurrentProject();

    state.terminalRunning = true;
    const entry = { cmd, cwdLabel, stdout: '...', stderr: '', exitCode: null };
    state.terminalEntries.push(entry);
    if (state.terminalEntries.length > 120) {
      state.terminalEntries.splice(0, state.terminalEntries.length - 120);
    }
    renderBottomPanelBody();

    try {
      const { data } = await wsApi(`/api/workspace/${encodeURIComponent(proj)}/terminal/exec`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ command: cmd, cwd: state.ps.terminalCwd || '' }),
      });
      if (state.disposed || token !== state.loadToken || proj !== state.project) return;
      if (data?.ok) {
        entry.stdout = data.stdout || '';
        entry.stderr = data.stderr || '';
        entry.exitCode = data.exit_code;
        if (typeof data.cwd === 'string') {
          state.ps.terminalCwd = data.cwd;
          persistCurrentProject();
        }
      } else {
        entry.stdout = '';
        entry.stderr = data?.error || 'Command failed';
        entry.exitCode = 1;
      }
      logOutput('terminal', `$ ${cmd} (exit ${entry.exitCode})`);
    } catch (err) {
      if (state.disposed || token !== state.loadToken || proj !== state.project) return;
      entry.stdout = '';
      entry.stderr = err.message;
      entry.exitCode = 1;
    } finally {
      if (!state.disposed && token === state.loadToken && proj === state.project) {
        state.terminalRunning = false;
        renderBottomPanelBody();
        panelBodyEl.querySelector('#vsc-term-input')?.focus();
        refreshProjectMeta();
      }
    }
  }

  // ── Quick Open / Command Palette / Project Switcher ──────────

  function getPaletteCommands() {
    return [
      { id: 'proj', label: 'Workspace: Switch Project...', sub: '@project', run: () => openPalette('projects', '@') },
      { id: 'browser', label: 'View: Open Browser Preview (Test UI & Comment)', sub: '⇧⌘U', run: () => openBrowserTab() },
      { id: 'browser-side', label: 'View: Open Browser Preview to Side', sub: 'Split', run: () => openBrowserTab({ splitRight: true }) },
      { id: 'save', label: 'File: Save Active Editor', sub: '⌘S', run: () => { const b = activeBuffer(); if (b) saveBuffer(b); } },
      { id: 'split', label: 'View: Split Editor Right', sub: '⌘\\', run: () => splitActiveEditorRight() },
      { id: 'left', label: 'View: Toggle Primary Side Bar', sub: '⌘B', run: () => { state.layout.leftVisible = !state.layout.leftVisible; applyLayout(); } },
      { id: 'bottom', label: 'View: Toggle Bottom Panel', sub: '⌘J', run: () => { state.layout.bottomVisible = !state.layout.bottomVisible; applyLayout(); } },
      { id: 'right', label: 'View: Toggle AI Chat Side Bar', sub: '⌥⌘B', run: () => { state.layout.rightVisible = !state.layout.rightVisible; applyLayout(); } },
      { id: 'swap', label: 'View: Swap Left / Right Sidebars', sub: 'Layout', run: () => { state.layout.sidebarsSwapped = !state.layout.sidebarsSwapped; applyLayout(); } },
      { id: 'term', label: 'Terminal: Focus Integrated Terminal', sub: 'Panel', run: () => { state.layout.bottomVisible = true; state.layout.bottomTab = 'terminal'; applyLayout(); renderBottomPanelBody(); panelBodyEl.querySelector('#vsc-term-input')?.focus(); } },
      { id: 'wrap', label: 'Editor: Toggle Word Wrap', sub: 'Alt+Z', run: () => { state.layout.wordWrap = !state.layout.wordWrap; applyLayout(); renderEditorsArea(); } },
      { id: 'minimap', label: 'Editor: Toggle Minimap', sub: 'View', run: () => { state.layout.minimap = !state.layout.minimap; applyLayout(); renderEditorsArea(); } },
      { id: 'font+', label: 'Editor: Increase Font Size', sub: 'Zoom In', run: () => { state.layout.fontSize = Math.min(18, state.layout.fontSize + 1); applyLayout(); renderEditorsArea(); } },
      { id: 'font-', label: 'Editor: Decrease Font Size', sub: 'Zoom Out', run: () => { state.layout.fontSize = Math.max(11, state.layout.fontSize - 1); applyLayout(); renderEditorsArea(); } },
      { id: 'reset', label: 'View: Reset Workspace Layout', sub: 'Defaults', run: () => resetWorkspaceLayout() },
    ];
  }

  function openPalette(mode = 'files', prefill = '') {
    state.paletteOpen = true;
    state.paletteMode = mode;
    state.paletteQuery = prefill;
    state.paletteSelected = 0;
    paletteBackdropEl.classList.add('open');
    paletteInputEl.value = prefill;
    renderPaletteList();
    requestAnimationFrame(() => {
      paletteInputEl.focus();
      paletteInputEl.setSelectionRange(prefill.length, prefill.length);
    });
  }

  function closePalette() {
    state.paletteOpen = false;
    paletteBackdropEl.classList.remove('open');
  }

  function getPaletteItems() {
    const raw = paletteInputEl.value || '';
    if (raw.startsWith('>')) {
      const q = raw.slice(1).trim().toLowerCase();
      return getPaletteCommands()
        .filter((c) => !q || c.label.toLowerCase().includes(q))
        .map((c) => ({ icon: '⌘', label: c.label, sub: c.sub, onSelect: c.run }));
    }
    if (raw.startsWith('@')) {
      const q = raw.slice(1).trim().toLowerCase();
      return state.projects
        .filter((p) => !q || p.name.toLowerCase().includes(q) || String(p.category || '').toLowerCase().includes(q))
        .map((p) => ({
          icon: p.name === state.project ? '●' : '📁',
          label: p.name,
          sub: `${p.status} · ${p.category || ''}${p.git_branch ? ` · ⎇ ${p.git_branch}` : ''}`,
          onSelect: () => switchProject(p.name),
        }));
    }
    if (raw.startsWith(':')) {
      const lineNum = Number(raw.slice(1).trim());
      return [{
        icon: '↕',
        label: lineNum > 0 ? `Go to line ${lineNum}` : 'Type a line number (e.g. :42)',
        sub: activeBuffer()?.path || '',
        onSelect: () => { if (lineNum > 0) jumpToLineInActiveEditor(lineNum); },
      }];
    }
    const q = raw.trim().toLowerCase();
    const recentSet = new Set(state.ps?.recentFiles || []);
    const merged = [...(state.ps?.recentFiles || []), ...state.allProjectFiles.filter((f) => !recentSet.has(f))];
    return merged
      .filter((f) => !q || f.toLowerCase().includes(q))
      .slice(0, 60)
      .map((f) => {
        const name = f.split('/').pop();
        const dir = f.includes('/') ? f.slice(0, f.lastIndexOf('/')) : '';
        return {
          icon: fileIconInfo(name).text,
          label: name,
          sub: dir || (recentSet.has(f) ? 'recent' : state.project),
          onSelect: () => openFileTab(f),
        };
      });
  }

  function renderPaletteList() {
    const items = getPaletteItems();
    state.paletteSelected = Math.max(0, Math.min(items.length - 1, state.paletteSelected));
    if (!items.length) {
      paletteListEl.innerHTML = '<div style="padding:12px;text-align:center;color:var(--vsc-text-muted);font-size:12px">No matching results</div>';
      return;
    }
    paletteListEl.innerHTML = items.map((it, idx) => `
      <button type="button" class="vsc-palette-item ${idx === state.paletteSelected ? 'selected' : ''}" data-pal-idx="${idx}">
        <span class="vsc-palette-item-main">
          <span class="mono" style="width:22px;text-align:center;color:var(--vsc-accent-bright);font-size:11px">${esc(it.icon)}</span>
          <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(it.label)}</span>
        </span>
        <span class="vsc-palette-sub">${esc(it.sub)}</span>
      </button>
    `).join('');
    paletteListEl.querySelectorAll('[data-pal-idx]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const picked = items[Number(btn.dataset.palIdx)];
        closePalette();
        picked?.onSelect();
      });
    });
  }

  function resetWorkspaceLayout() {
    const lastProject = state.project;
    Object.assign(state.layout, { ...DEFAULT_LAYOUT, lastProject });
    applyLayout();
    renderPrimarySidebar();
    renderEditorsArea();
    renderBottomPanelBody();
    window.toast?.('📐 Đã đặt lại bố cục Workspace mặc định');
  }

  // ── Top Bar, Activity Bar, Panel & Global Keyboard Bindings ──

  rootEl.querySelector('#vsc-proj-switcher')?.addEventListener('click', () => openPalette('projects', '@'));
  rootEl.querySelector('#vsc-sb-project')?.addEventListener('click', () => openPalette('projects', '@'));
  rootEl.querySelector('#vsc-cmd-pill')?.addEventListener('click', () => openPalette('files', ''));
  rootEl.querySelector('#vsc-act-palette')?.addEventListener('click', () => openPalette('commands', '>'));
  rootEl.querySelector('#vsc-open-browser')?.addEventListener('click', () => openBrowserTab());
  rootEl.querySelector('#vsc-open-overview')?.addEventListener('click', () => {
    if (!state.project) return;
    if (typeof window.navigateTo === 'function') window.navigateTo('project', { project: state.project, tab: 'overview' });
    else window.openProjectWorkspace?.(state.project, 'overview');
  });

  const openNavEntry = (entry) => {
    if (!entry) return;
    if (entry.kind === 'browser' || entry.key === 'browser:preview') {
      openBrowserTab();
    } else if (entry.kind === 'diff' && entry.path) {
      openDiffTab(entry.path);
    } else if (entry.path) {
      openFileTab(entry.path, { line: entry.line, recordHistory: false });
    }
  };

  rootEl.querySelector('#vsc-nav-back')?.addEventListener('click', () => {
    const prev = state.navBack.pop();
    if (!prev) return;
    const cur = activeBuffer();
    if (cur) state.navForward.push({ key: cur.key, kind: cur.kind, path: cur.path, line: cur.cursorLine || 1 });
    openNavEntry(prev);
  });
  rootEl.querySelector('#vsc-nav-fwd')?.addEventListener('click', () => {
    const nxt = state.navForward.pop();
    if (!nxt) return;
    const cur = activeBuffer();
    if (cur) state.navBack.push({ key: cur.key, kind: cur.kind, path: cur.path, line: cur.cursorLine || 1 });
    openNavEntry(nxt);
  });

  rootEl.querySelector('#vsc-toggle-left')?.addEventListener('click', () => {
    state.layout.leftVisible = !state.layout.leftVisible;
    if (state.layout.leftVisible && window.innerWidth <= 768) state.layout.rightVisible = false;
    applyLayout();
    redrawAllMinimaps();
  });
  rootEl.querySelector('#vsc-toggle-bottom')?.addEventListener('click', () => {
    state.layout.bottomVisible = !state.layout.bottomVisible;
    if (!state.layout.bottomVisible) state.layout.bottomMaximized = false;
    applyLayout();
    if (state.layout.bottomVisible) renderBottomPanelBody();
    redrawAllMinimaps();
  });
  rootEl.querySelector('#vsc-toggle-right')?.addEventListener('click', () => {
    state.layout.rightVisible = !state.layout.rightVisible;
    if (state.layout.rightVisible && window.innerWidth <= 768) state.layout.leftVisible = false;
    applyLayout();
    redrawAllMinimaps();
  });
  rootEl.querySelector('#vsc-swap-sidebars')?.addEventListener('click', () => {
    state.layout.sidebarsSwapped = !state.layout.sidebarsSwapped;
    applyLayout();
    window.toast?.(state.layout.sidebarsSwapped ? '⇄ Đã chuyển AI Chat sang trái, Explorer sang phải' : '⇄ Đã chuyển Explorer sang trái, AI Chat sang phải');
  });

  // Primary sidebar view tabs (Files / Search / Git)
  rootEl.querySelectorAll('.vsc-pri-tab[data-act]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const target = btn.dataset.act;
      if (!target) return;
      state.layout.leftVisible = true;
      state.layout.activity = target;
      applyLayout();
      renderPrimarySidebar();
      if (target === 'search') {
        primaryBodyEl.querySelector('#vsc-search-q')?.focus();
      }
      redrawAllMinimaps();
    });
  });

  rootEl.querySelector('#vsc-act-settings')?.addEventListener('click', (e) => {
    e.stopPropagation();
    const rect = e.currentTarget.getBoundingClientRect();
    const items = [
      { label: `Word Wrap: ${state.layout.wordWrap ? 'ON' : 'OFF'}`, action: () => { state.layout.wordWrap = !state.layout.wordWrap; applyLayout(); renderEditorsArea(); } },
      { label: `Minimap: ${state.layout.minimap ? 'ON' : 'OFF'}`, action: () => { state.layout.minimap = !state.layout.minimap; applyLayout(); renderEditorsArea(); } },
      { label: `Tab Size: ${state.layout.tabSize} spaces`, action: () => { state.layout.tabSize = state.layout.tabSize === 2 ? 4 : 2; applyLayout(); } },
      { label: `Font Size: ${state.layout.fontSize}px (+1)`, action: () => { state.layout.fontSize = Math.min(18, state.layout.fontSize + 1); applyLayout(); renderEditorsArea(); } },
      { label: `Font Size: ${state.layout.fontSize}px (-1)`, action: () => { state.layout.fontSize = Math.max(11, state.layout.fontSize - 1); applyLayout(); renderEditorsArea(); } },
      { sep: true },
      { label: 'Swap Sidebars (Left ↔ Right)', action: () => { state.layout.sidebarsSwapped = !state.layout.sidebarsSwapped; applyLayout(); } },
      { label: 'Reset Workspace Layout', action: () => resetWorkspaceLayout() },
    ];
    ctxMenuEl.innerHTML = items.map((it, i) =>
      it.sep ? '<div class="vsc-ctx-sep"></div>' : `<button type="button" class="vsc-ctx-item" data-set-idx="${i}">${esc(it.label)}</button>`
    ).join('');
    ctxMenuEl.style.left = `${Math.max(8, Math.min(rect.right - 210, window.innerWidth - 220))}px`;
    ctxMenuEl.style.top = `${Math.min(rect.bottom + 6, window.innerHeight - 240)}px`;
    ctxMenuEl.classList.add('open');
    ctxMenuEl.querySelectorAll('[data-set-idx]').forEach((b) => {
      b.addEventListener('click', () => { closeContextMenu(); items[Number(b.dataset.setIdx)]?.action(); });
    });
  });

  // Bottom Panel Header Bindings
  rootEl.querySelectorAll('.vsc-panel-tab[data-btab]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.layout.bottomTab = btn.dataset.btab;
      state.layout.bottomVisible = true;
      applyLayout();
      renderBottomPanelBody();
      if (state.layout.bottomTab === 'terminal') {
        panelBodyEl.querySelector('#vsc-term-input')?.focus();
      }
    });
  });
  rootEl.querySelector('#vsc-panel-filter')?.addEventListener('input', (e) => {
    state.panelFilter = e.target.value;
    renderBottomPanelBody();
  });
  rootEl.querySelector('#vsc-panel-clear')?.addEventListener('click', () => {
    if (state.layout.bottomTab === 'output') state.outputLogs = [];
    else if (state.layout.bottomTab === 'debug') state.debugLogs = [];
    else if (state.layout.bottomTab === 'terminal') state.terminalEntries = [];
    renderBottomPanelBody();
  });
  rootEl.querySelector('#vsc-panel-max')?.addEventListener('click', () => {
    state.layout.bottomMaximized = !state.layout.bottomMaximized;
    applyLayout();
    redrawAllMinimaps();
  });
  rootEl.querySelector('#vsc-panel-close')?.addEventListener('click', () => {
    state.layout.bottomVisible = false;
    state.layout.bottomMaximized = false;
    applyLayout();
    redrawAllMinimaps();
  });

  // Secondary AI Sidebar Header Bindings
  rootEl.querySelector('#vsc-sec-max')?.addEventListener('click', () => {
    state.layout.rightVisible = true;
    state.layout.rightMaximized = !state.layout.rightMaximized;
    applyLayout();
    redrawAllMinimaps();
  });
  rootEl.querySelector('#vsc-sec-close')?.addEventListener('click', () => {
    state.layout.rightVisible = false;
    state.layout.rightMaximized = false;
    applyLayout();
    redrawAllMinimaps();
  });
  rootEl.querySelector('#vsc-sb-cli')?.addEventListener('click', () => {
    state.layout.rightVisible = !state.layout.rightVisible;
    if (!state.layout.rightVisible) state.layout.rightMaximized = false;
    applyLayout();
    redrawAllMinimaps();
  });

  // Status Bar click actions
  rootEl.querySelector('#vsc-sb-git')?.addEventListener('click', () => {
    state.layout.leftVisible = true;
    state.layout.activity = 'git';
    applyLayout();
    renderPrimarySidebar();
  });
  rootEl.querySelector('#vsc-sb-problems')?.addEventListener('click', () => {
    if (state.layout.bottomVisible && state.layout.bottomTab === 'problems') {
      state.layout.bottomVisible = false;
    } else {
      state.layout.bottomVisible = true;
      state.layout.bottomTab = 'problems';
    }
    applyLayout();
    renderBottomPanelBody();
  });
  rootEl.querySelector('#vsc-sb-cursor')?.addEventListener('click', () => openPalette('goto', ':'));
  rootEl.querySelector('#vsc-sb-indent')?.addEventListener('click', () => {
    state.layout.tabSize = state.layout.tabSize === 2 ? 4 : 2;
    applyLayout();
  });
  rootEl.querySelector('#vsc-sb-wrap')?.addEventListener('click', () => {
    state.layout.wordWrap = !state.layout.wordWrap;
    applyLayout();
    renderEditorsArea();
  });
  rootEl.querySelector('#vsc-sb-reset-layout')?.addEventListener('click', () => resetWorkspaceLayout());

  // Palette Events
  paletteBackdropEl.addEventListener('click', (e) => {
    if (e.target === paletteBackdropEl) closePalette();
  });
  paletteInputEl.addEventListener('input', () => {
    state.paletteSelected = 0;
    renderPaletteList();
  });
  paletteInputEl.addEventListener('keydown', (e) => {
    const items = getPaletteItems();
    if (e.key === 'Escape') {
      e.preventDefault();
      closePalette();
    } else if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (items.length) {
        state.paletteSelected = (state.paletteSelected + 1) % items.length;
        renderPaletteList();
      }
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (items.length) {
        state.paletteSelected = (state.paletteSelected - 1 + items.length) % items.length;
        renderPaletteList();
      }
    } else if (e.key === 'Enter') {
      e.preventDefault();
      const picked = items[state.paletteSelected];
      closePalette();
      picked?.onSelect();
    }
  });

  // Global document clicks & keyboard shortcuts (active only when workspace section is visible)
  const onDocClick = (e) => {
    if (!ctxMenuEl.contains(e.target)) closeContextMenu();
  };
  const onKeyDown = (e) => {
    const sec = document.getElementById('page-workspace');
    if (!sec || !sec.classList.contains('active')) return;
    const mod = e.metaKey || e.ctrlKey;

    if (mod && !e.shiftKey && !e.altKey && e.key.toLowerCase() === 'p') {
      e.preventDefault();
      openPalette('files', '');
      return;
    }
    if (mod && e.shiftKey && !e.altKey && e.key.toLowerCase() === 'p') {
      e.preventDefault();
      openPalette('commands', '>');
      return;
    }
    if (mod && !e.shiftKey && !e.altKey && e.key.toLowerCase() === 'b') {
      e.preventDefault();
      state.layout.leftVisible = !state.layout.leftVisible;
      applyLayout();
      redrawAllMinimaps();
      return;
    }
    if (mod && e.altKey && e.key.toLowerCase() === 'b') {
      e.preventDefault();
      state.layout.rightVisible = !state.layout.rightVisible;
      applyLayout();
      redrawAllMinimaps();
      return;
    }
    if (mod && !e.shiftKey && !e.altKey && e.key.toLowerCase() === 'j') {
      e.preventDefault();
      state.layout.bottomVisible = !state.layout.bottomVisible;
      if (!state.layout.bottomVisible) state.layout.bottomMaximized = false;
      applyLayout();
      if (state.layout.bottomVisible) renderBottomPanelBody();
      redrawAllMinimaps();
      return;
    }
    if (mod && !e.shiftKey && !e.altKey && e.key.toLowerCase() === 's') {
      e.preventDefault();
      const b = activeBuffer();
      if (b) saveBuffer(b);
      return;
    }
    if (mod && !e.shiftKey && !e.altKey && e.key === '\\') {
      e.preventDefault();
      const b = activeBuffer();
      if (!b || b.kind === 'browser' || b.key === 'browser:preview') return;
      splitActiveEditorRight();
      return;
    }
    if (mod && !e.shiftKey && !e.altKey && e.key.toLowerCase() === 'f') {
      if (activeBuffer()?.kind === 'file') {
        e.preventDefault();
        state.findOpen = true;
        renderEditorsArea();
        editorsAreaEl.querySelector('#vsc-find-input')?.focus();
      }
      return;
    }
    if (mod && e.shiftKey && !e.altKey && e.key.toLowerCase() === 'u') {
      e.preventDefault();
      openBrowserTab();
      return;
    }
    if (mod && e.shiftKey && e.key.toLowerCase() === 'f') {
      e.preventDefault();
      state.layout.leftVisible = true;
      state.layout.activity = 'search';
      applyLayout();
      renderPrimarySidebar();
      primaryEl.querySelector('#vsc-search-q')?.focus();
      return;
    }
    if (e.ctrlKey && !e.metaKey && e.key.toLowerCase() === 'g') {
      e.preventDefault();
      openPalette('goto', ':');
      return;
    }
    if (mod && e.altKey && !e.shiftKey && e.key.toLowerCase() === 'c') {
      const targetPath = (primaryEl.contains(document.activeElement) && state.selectedTreePath)
        ? state.selectedTreePath
        : activeBuffer()?.path;
      if (targetPath && targetPath !== 'browser:preview') {
        e.preventDefault();
        copyTextToClipboard(fullAbsPath(targetPath), 'Copied Path');
        return;
      }
    }
    if (mod && e.altKey && e.shiftKey && e.key.toLowerCase() === 'c') {
      const targetPath = (primaryEl.contains(document.activeElement) && state.selectedTreePath)
        ? state.selectedTreePath
        : activeBuffer()?.path;
      if (targetPath && targetPath !== 'browser:preview') {
        e.preventDefault();
        copyTextToClipboard(targetPath, 'Copied Relative Path');
        return;
      }
    }

    // Explorer-scoped file shortcuts (never hijack inputs, editors, or text selections)
    const activeEl = document.activeElement;
    const isEditable = Boolean(
      activeEl && (
        activeEl.tagName === 'INPUT'
        || activeEl.tagName === 'TEXTAREA'
        || activeEl.tagName === 'SELECT'
        || activeEl.isContentEditable
      )
    );
    const hasTextSel = Boolean(window.getSelection && String(window.getSelection()).length > 0);
    const inExplorer = !isEditable && !hasTextSel && state.layout.activity === 'explorer'
      && Boolean(primaryEl.contains(activeEl)) && Boolean(state.selectedTreePath);
    if (inExplorer) {
      const selPath = state.selectedTreePath;
      const selKind = state.selectedTreeKind || (state.treeCache.has(selPath) ? 'dir' : 'file');
      const selBase = selKind === 'dir' ? selPath : (selPath.includes('/') ? selPath.slice(0, selPath.lastIndexOf('/')) : '');
      if (mod && !e.shiftKey && !e.altKey && e.key.toLowerCase() === 'c') {
        e.preventDefault();
        setTreeClipboard('copy', selPath, selKind);
        return;
      }
      if (mod && !e.shiftKey && !e.altKey && e.key.toLowerCase() === 'x') {
        e.preventDefault();
        setTreeClipboard('cut', selPath, selKind);
        return;
      }
      if (mod && !e.shiftKey && !e.altKey && e.key.toLowerCase() === 'v' && state.treeClipboard) {
        e.preventDefault();
        pasteIntoDir(selBase);
        return;
      }
      if (e.key === 'F2') {
        e.preventDefault();
        promptRenameEntry(selPath);
        return;
      }
      if ((mod && e.key === 'Backspace') || e.key === 'Delete') {
        e.preventDefault();
        promptDeleteEntry(selPath);
        return;
      }
    }

    if (e.key === 'Escape') {
      if (state.paletteOpen) closePalette();
      else if (ctxMenuEl.classList.contains('open')) closeContextMenu();
      else if (state.treeClipboard?.mode === 'cut') {
        state.treeClipboard = null;
        if (state.layout.activity === 'explorer') renderExplorerView();
      }
    }
  };
  let _resizeTimer = null;
  const onResize = () => {
    clearTimeout(_resizeTimer);
    _resizeTimer = setTimeout(() => redrawAllMinimaps(), 120);
  };

  document.addEventListener('click', onDocClick);
  document.addEventListener('keydown', onKeyDown);
  window.addEventListener('resize', onResize);

  _activeCleanup = () => {
    mountAborted = true;
    state.disposed = true;
    persistCurrentProject();
    destroyAllBrowserInstances({ stopChrome: false });
    clearTimeout(_searchDebounce);
    clearTimeout(_resizeTimer);
    document.removeEventListener('click', onDocClick);
    document.removeEventListener('keydown', onKeyDown);
    window.removeEventListener('resize', onResize);
    if (typeof chatHostEl._agCleanup === 'function') {
      try { chatHostEl._agCleanup(); } catch (_) {}
      chatHostEl._agCleanup = null;
    }
  };

  if (isStaleMount()) {
    _activeCleanup();
    return;
  }

  _activeController = {
    isMountedIn: (el) => el === rootEl && !state.disposed && rootEl.querySelector('#vsc-shell'),
    getProject: () => state.project,
    switchProject,
    openFileTab,
  };

  applyLayout();
  if (state.project) {
    await switchProject(state.project, { pushUrl: !window.location.pathname.startsWith('/workspace/') });
  } else {
    updateHeaderProjectUi();
    renderPrimarySidebar();
    renderEditorsArea();
    renderBottomPanelBody();
  }
}

export function openProjectInWorkspace(projectSlug) {
  if (typeof window.navigateTo === 'function') {
    window.navigateTo('workspace', { project: projectSlug });
  }
}

window.sfVscodeWorkspace = {
  loadWorkspacePage,
  openProjectInWorkspace,
  cleanupWorkspace,
};

// Auto-hydrate if user loaded /workspace or /workspace/<slug> directly
if (document.getElementById('page-workspace')?.classList.contains('active')) {
  const m = window.location.pathname.match(/^\/workspace\/([^/]+)\/?$/);
  loadWorkspacePage(m ? safeDecode(m[1]) : null);
}
