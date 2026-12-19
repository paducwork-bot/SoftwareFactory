// SoftwareFactory Agent Chat — Antigravity-inspired Persistent Multi-CLI Chat Workspace
import {
  bindChatVisualEvents,
  hasWideVisualHtml,
  isVisualFenceLang,
  renderStreamingVisualPlaceholder,
  renderVisualFence,
} from './chat-visuals.js?v=2';
import { apiJson } from './api-json.js?v=1';

const FACTORY_PROJECT_SLUG = 'factory';

const ADAPTER_META = {
  agy_local: { label: 'Antigravity CLI', tabLabel: 'Antigravity', short: 'AG', svg: '/assets/brands/antigravity.svg' },
  gemini_local: { label: 'Gemini CLI', tabLabel: 'Gemini', short: 'GM', svg: '/assets/brands/gemini-color.svg' },
  claude_local: { label: 'Claude Code', tabLabel: 'Claude Code', short: 'CC', svg: '/assets/brands/claude-color.svg' },
  codex_local: { label: 'OpenAI Codex', tabLabel: 'Codex', short: 'CX', svg: '/assets/brands/codex-color.svg' },
  opencode_local: { label: 'OpenCode', tabLabel: 'OpenCode', short: 'OC', svg: '/assets/brands/opencode-logo-dark-square.svg' },
  cursor_local: { label: 'Cursor Agent', tabLabel: 'Cursor', short: 'CU', svg: '/assets/brands/cursor-dark.svg' },
  ollama_local: { label: 'Ollama', tabLabel: 'Ollama', short: 'OL', svg: '' },
  custom_cli: { label: 'Custom CLI', tabLabel: 'Custom', short: 'SH', svg: '' },
  openai_api: { label: 'OpenAI API', tabLabel: 'OpenAI', short: 'OA', svg: '/assets/brands/codex-color.svg' },
  anthropic_api: { label: 'Anthropic API', tabLabel: 'Anthropic', short: 'AN', svg: '/assets/brands/claude-color.svg' },
  gemini_api: { label: 'Gemini API', tabLabel: 'Gemini API', short: 'GA', svg: '/assets/brands/gemini-color.svg' },
  openrouter_api: { label: 'OpenRouter', tabLabel: 'OpenRouter', short: 'OR', svg: '' },
  deepseek_api: { label: 'DeepSeek API', tabLabel: 'DeepSeek', short: 'DS', svg: '' },
  groq_api: { label: 'Groq API', tabLabel: 'Groq', short: 'GQ', svg: '' },
  xai_api: { label: 'xAI (Grok)', tabLabel: 'Grok', short: 'XA', svg: '' },
};
const _DYNAMIC_ADAPTER_META = new Map();

function syncDynamicAdapterMeta(adaptersList) {
  if (!Array.isArray(adaptersList)) return;
  for (const a of adaptersList) {
    if (!a || !a.id) continue;
    _DYNAMIC_ADAPTER_META.set(a.id, {
      label: a.label || a.id,
      tabLabel: a.label || a.id,
      short: (a.icon || a.id.slice(0, 2)).toUpperCase(),
      svg: a.brand_svg || '',
    });
  }
}

const ICONS = {
  panel: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="3"/><path d="M9 3v18"/></svg>',
  search: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>',
  plus: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 5v14"/><path d="M5 12h14"/></svg>',
  folder: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/></svg>',
  monitor: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8"/><path d="M12 16v4"/></svg>',
  branch: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><circle cx="6" cy="6" r="2.5"/><circle cx="18" cy="6" r="2.5"/><circle cx="6" cy="18" r="2.5"/><path d="M6 8.5v7"/><path d="M18 8.5c0 4-3 5.5-12 5.5"/></svg>',
  shield: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3 5 6v6c0 4.5 3 7.5 7 9 4-1.5 7-4.5 7-9V6l-7-3Z"/></svg>',
  zap: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>',
  layers: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m12 3 9 4.5-9 4.5-9-4.5L12 3Z"/><path d="m3 12 9 4.5 9-4.5"/><path d="m3 16.5 9 4.5 9-4.5"/></svg>',
  slides: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/></svg>',
  arrowRight: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h14"/><path d="m13 6 6 6-6 6"/></svg>',
  stopSquare: '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>',
  refresh: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg>',
  edit: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"/></svg>',
  archive: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="4" width="20" height="5" rx="1.5"/><path d="M4 9v9a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9"/><path d="M10 13h4"/></svg>',
  check: '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.7" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg>',
  planDoc: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="3" width="16" height="18" rx="2"/><path d="M8 8h8"/><path d="M8 12h8"/><path d="M8 16h5"/></svg>',
  target: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1.5" fill="currentColor"/></svg>',
  copy: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>',
  users: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>',
  paperclip: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m21.44 11.05-9.19 9.19a6 6 0 0 1-8.49-8.49l8.57-8.57A4 4 0 1 1 18 8.84l-8.59 8.57a2 2 0 0 1-2.83-2.83l8.49-8.48"/></svg>',
  close: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg>',
  pin: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 17v5"/><path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z"/></svg>',
  arrowLeft: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M19 12H5"/><path d="m12 19-7-7 7-7"/></svg>',
  external: '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M7 17 17 7"/><path d="M7 7h10v10"/></svg>',
  emblem: '<svg width="30" height="30" viewBox="0 0 64 64" fill="none"><path d="M32 10C22.5 10 17.5 31.5 11 50.5C9.8 54 13.5 56 16.3 53.5C21.8 48.6 25.5 41.5 32 41.5C38.5 41.5 42.2 48.6 47.7 53.5C50.5 56 54.2 54 53 50.5C46.5 31.5 41.5 10 32 10Z" fill="currentColor"/></svg>',
  historyClock: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/><path d="M12 7v5l3 2"/></svg>',
  settingsGear: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9c.26.6.85 1 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>',
  composeBox: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.375 2.625a2.121 2.121 0 1 1 3 3L12 15l-4 1 1-4Z"/></svg>',
  laptop: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="12" rx="2"/><path d="M2 20h20"/></svg>',
  shieldAlert: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3 5 6v6c0 4.5 3 7.5 7 9 4-1.5 7-4.5 7-9V6l-7-3Z"/><path d="M12 8.5v4"/><circle cx="12" cy="15.5" r=".6" fill="currentColor"/></svg>',
  brain: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round"><path d="M9.5 3a3.5 3.5 0 0 0-3.2 2.1A3.5 3.5 0 0 0 4 8.5a3.5 3.5 0 0 0 .8 2.3A3.5 3.5 0 0 0 4 13a3.5 3.5 0 0 0 2.5 3.3A3.5 3.5 0 0 0 9.5 21h.5V3h-.5Z"/><path d="M14.5 3a3.5 3.5 0 0 1 3.2 2.1A3.5 3.5 0 0 1 20 8.5a3.5 3.5 0 0 1-.8 2.3A3.5 3.5 0 0 1 20 13a3.5 3.5 0 0 1-2.5 3.3A3.5 3.5 0 0 1 14.5 21H14V3h.5Z"/><path d="M10 8.5H7.5"/><path d="M14 8.5h2.5"/><path d="M10 14.5H8"/><path d="M14 14.5h2"/></svg>',
  sparkCursor: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round"><path d="m11 11 9 3-4 1.5L14.5 20 11 11Z"/><path d="M11 4v2"/><path d="M5 11h2"/><path d="m6.5 6.5 1.5 1.5"/><path d="m15.5 6.5-1.5 1.5"/><path d="m6.5 15.5 1.5-1.5"/></svg>',
  arrowUp: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><path d="M12 19V5"/><path d="m6 11 6-6 6 6"/></svg>',
  codexMark: '<svg width="48" height="48" viewBox="0 0 48 48" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M17.5 10.5c1.8-2.8 5.6-3.4 8.2-1.4 2.8-1.9 6.6-1 8.2 2 3.1.9 5 4.2 4.1 7.4 2.4 2.4 2.4 6.4 0 8.8.9 3.2-1 6.5-4.1 7.4-1.6 3-5.4 3.9-8.2 2-2.6 2-6.4 1.4-8.2-1.4-3.2-.6-5.4-3.7-4.7-7-2.6-2.2-2.8-6.2-.5-8.7-.9-3.2 1.1-6.5 4.3-7.3.3-.6.6-1.2.9-1.8Z"/><path d="m19 20.5 4 3.5-4 3.5"/><path d="M25.5 28.5H30"/></svg>',
  claudeMark: '<svg width="46" height="46" viewBox="0 0 48 48" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><path d="M24 8v32"/><path d="M8 24h32"/><path d="m12.7 12.7 22.6 22.6"/><path d="m35.3 12.7-22.6 22.6"/></svg>',
  geminiMark: '<svg width="46" height="46" viewBox="0 0 48 48" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linejoin="round"><path d="M24 7c2.2 10.2 6.8 14.8 17 17-10.2 2.2-14.8 6.8-17 17-2.2-10.2-6.8-14.8-17-17 10.2-2.2 14.8-6.8 17-17Z"/></svg>',
};

function fmtGbOrTb(gb) {
  if (gb == null || Number.isNaN(Number(gb))) return '—';
  const n = Number(gb);
  return n >= 1024 ? `${(n / 1024).toFixed(2)} TiB` : `${n.toFixed(1)} GiB`;
}

function fmtTokShort(n) {
  if (n == null || Number.isNaN(Number(n))) return '0';
  const v = Number(n);
  if (v >= 1e6) return `${(v / 1e6).toFixed(1)}M`;
  if (v >= 1e3) return `${(v / 1e3).toFixed(1)}K`;
  return String(v);
}

function fmtRamGb(mb) {
  if (mb == null || Number.isNaN(Number(mb))) return '—';
  return `${(Number(mb) / 1024).toFixed(1)} GB`;
}

function healthColor(st) {
  if (st === 'critical') return 'var(--red)';
  if (st === 'warning') return 'var(--yellow)';
  return 'var(--green)';
}

const _PROJECT_DISPLAY_NAMES = new Map([[FACTORY_PROJECT_SLUG, 'SoftwareFactory']]);

function syncProjectDisplayNames(projects) {
  _PROJECT_DISPLAY_NAMES.clear();
  _PROJECT_DISPLAY_NAMES.set(FACTORY_PROJECT_SLUG, 'SoftwareFactory');
  if (!Array.isArray(projects)) return;
  for (const p of projects) {
    if (!p || !p.name) continue;
    if (p.display_name) _PROJECT_DISPLAY_NAMES.set(p.name, p.display_name);
  }
}

function projectDisplayName(slug) {
  if (!slug) return '';
  if (_PROJECT_DISPLAY_NAMES.has(slug)) return _PROJECT_DISPLAY_NAMES.get(slug);
  if (slug === FACTORY_PROJECT_SLUG) return 'SoftwareFactory';
  return slug;
}

const CHAT_REQUEST_BYTES = 1024 * 1024;
const chatEncoder = new TextEncoder();

function chatBody(payload) {
  const body = JSON.stringify(payload);
  if (chatEncoder.encode(body).byteLength > CHAT_REQUEST_BYTES) {
    throw new Error('Yêu cầu vượt 1 MiB. Hãy đính kèm tệp hoặc chia tin nhắn.');
  }
  return body;
}

function updateChatSize(input) {
  const hint = input?.parentElement.querySelector('[data-chat-size]');
  if (!hint) return;
  const value = input.value;
  hint.hidden = value.length < 4096;
  if (hint.hidden) return;
  const size = chatEncoder.encode(JSON.stringify(value)).byteLength;
  let count = 0;
  for (const _ of value) count++;
  hint.textContent = count.toLocaleString('vi-VN') + ' ký tự · '
    + Math.ceil(size / 1024) + ' KiB nội dung · tối đa 1 MiB cho cả yêu cầu';
  hint.style.color = size >= CHAT_REQUEST_BYTES ? 'var(--red)' : 'var(--ag-text-muted)';
}

const CHAT_MODES = {
  review: {
    id: 'review',
    label: 'Review',
    short: 'Review',
    desc: 'Chỉ đọc, phân tích & đề xuất diff/plan trước khi sửa',
    cssClass: 'is-review',
  },
  auto: {
    id: 'auto',
    label: 'Auto',
    short: 'Auto',
    desc: 'Đọc và sửa mã. Docker và Chrome phụ thuộc vào quyền của dự án và công cụ hỗ trợ.',
    cssClass: 'is-auto',
  },
  turbo: {
    id: 'turbo',
    label: 'Turbo',
    short: 'Turbo',
    desc: 'Tự duyệt lệnh nâng cao. Khi dự án cho phép Docker, lệnh có thể tác động tới máy chủ.',
    cssClass: 'is-turbo',
  },
};

const CHAT_MODE_ORDER = ['review', 'auto', 'turbo'];

function normalizeChatMode(raw) {
  const m = String(raw || '').trim().toLowerCase();
  if (['review', 'request_review', 'request-review', 'readonly', 'read-only', 'qa', 'plan', 'plan_single', 'planning'].includes(m)) return 'review';
  if (m === 'turbo' || m === 'full_auto' || m === 'full-auto' || m === 'yolo') return 'turbo';
  return !m || m === 'auto' ? 'auto' : 'review';
}

function normalizeWorkflowMode(raw) {
  const w = String(raw || '').trim().toLowerCase();
  if (w === 'plan' || w === 'planning') return 'plan';
  if (w === 'goal') return 'goal';
  return '';
}

function normalizePlanEngine(raw) {
  return String(raw || '').trim().toLowerCase() === 'single' ? 'single' : 'multi';
}

function chatModeMeta(modeId) {
  return CHAT_MODES[normalizeChatMode(modeId)] || CHAT_MODES.auto;
}

function chatModeIcon(modeId) {
  const m = normalizeChatMode(modeId);
  if (m === 'turbo') return ICONS.zap;
  if (m === 'review') return ICONS.shield;
  return ICONS.shieldAlert;
}

const SLASH_COMMANDS = [
  { cmd: '/plan', desc: 'Bật/tắt Plan Mode ngay trong chat hiện tại (Multi-model hoặc 1 model)' },
  { cmd: '/goal', desc: 'Bật/chạy Goal Mode tự trị (thực thi → tự test/verify → lặp đến khi đạt mục tiêu)' },
  { cmd: '/slide', desc: 'Xuất báo cáo dạng Slide trực quan tràn khung (KPI, biểu đồ, bảng màu)' },
  { cmd: '/report', desc: 'Tạo báo cáo phân tích trực quan kèm biểu đồ & bảng dữ liệu' },
  { cmd: '/chart', desc: 'Vẽ biểu đồ so sánh (cột, tròn/donut, xu hướng) cho câu hỏi này' },
  { cmd: '/visual', desc: 'Bật/tắt chế độ tự động vẽ Slide & Biểu đồ theo câu hỏi' },
  { cmd: '/review', desc: 'Chế độ Review (chỉ đọc, phân tích & đề xuất)' },
  { cmd: '/auto', desc: 'Đọc và sửa mã. Docker và Chrome theo quyền dự án.' },
  { cmd: '/turbo', desc: 'Chế độ Turbo (toàn quyền Auto + lệnh hệ thống trong phạm vi Factory cho phép)' },
  { cmd: '/autoexec', desc: 'Bật/tắt tự triển khai bằng Auto sau đồng thuận cho lượt Plan kế tiếp' },
  { cmd: '/compact', desc: 'Nén lịch sử ngữ cảnh của cuộc hội thoại hiện tại' },
  { cmd: '/clear', desc: 'Bắt đầu cuộc hội thoại mới' },
];

const PLANNING_ROLES = {
  architect: {
    id: 'architect',
    name: 'Architect',
    label: 'Kiến trúc sư',
    color: 'var(--accent)',
    persona: 'Design clean system architecture, data contracts, module boundaries, backward compatibility, and maintainable interfaces.',
  },
  critic: {
    id: 'critic',
    name: 'Critic',
    label: 'Phản biện',
    color: 'var(--orange)',
    persona: "Act as a rigorous Devil's Advocate. Challenge hidden assumptions, uncover edge cases, race conditions, security/storage/RAM risks, tight coupling, and over-engineering.",
  },
  pragmatist: {
    id: 'pragmatist',
    name: 'Pragmatist',
    label: 'Thực thi & Tối ưu',
    color: 'var(--cyan)',
    persona: 'Prioritize minimal blast radius, vertical incremental delivery, concrete file-level execution steps, testability, and operational simplicity.',
  },
  security: {
    id: 'security',
    name: 'Security & Ops',
    label: 'Bảo mật & Vận hành',
    color: 'var(--purple)',
    persona: 'Focus on threat modeling, auth/CSRF, sandbox and storage boundaries, failure recovery, observability, and safe migration/rollback.',
  },
  executor: {
    id: 'executor',
    name: 'Executor',
    label: 'Thực thi',
    color: 'var(--green)',
    persona: 'Full-permission implementation and verification agent.',
  },
};

const PLANNING_ROLE_ORDER = ['architect', 'critic', 'pragmatist', 'security'];

function roleMeta(role) {
  return PLANNING_ROLES[role] || {
    id: role || 'member',
    name: role || 'Agent',
    label: role || 'Thành viên',
    color: 'var(--accent)',
    persona: '',
  };
}

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function formatRelativeTime(iso) {
  if (!iso) return '';
  const ts = Date.parse(iso);
  if (Number.isNaN(ts)) return '';
  const diffSec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
  if (diffSec < 60) return 'now';
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) return `${mins}m`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h`;
  const days = Math.floor(hrs / 24);
  if (days < 30) return `${days}d`;
  return `${Math.floor(days / 30)}mo`;
}

function formatClock(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso).slice(11, 16);
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

function adapterMeta(adapterId) {
  if (!adapterId) return { label: 'Auto (Policy Default)', short: 'AI', svg: '/assets/brands/antigravity.svg' };
  return ADAPTER_META[adapterId] || _DYNAMIC_ADAPTER_META.get(adapterId) || { label: adapterId, short: adapterId.slice(0, 2).toUpperCase(), svg: '' };
}

function renderAdapterBadgeIcon(adapterId) {
  const m = adapterMeta(adapterId);
  if (m.svg) {
    return `<img class="ag-brand-icon" src="${esc(m.svg)}" alt="" loading="lazy">`;
  }
  return `<span class="ag-brand-fallback">${esc(m.short)}</span>`;
}

// ── Safe Lightweight Markdown Renderer (zero external deps, XSS-safe) ──

const _HL_LANGS = new Set([
  'js', 'jsx', 'ts', 'tsx', 'javascript', 'typescript', 'py', 'python',
  'json', 'bash', 'sh', 'zsh', 'sql', 'css', 'go', 'rust', 'rs', 'yaml', 'yml',
]);

const _HL_TOKEN_RE = /\/\/[^\n]*|#[^\n]*|\/\*[\s\S]*?\*\/|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`|\b(?:const|let|var|function|return|async|await|if|else|for|while|switch|case|break|continue|try|catch|finally|throw|new|class|extends|import|export|from|default|def|elif|pass|with|as|lambda|yield|raise|in|not|and|or|is|None|True|False|true|false|null|undefined|SELECT|FROM|WHERE|INSERT|INTO|UPDATE|DELETE|CREATE|TABLE|INDEX|JOIN|LEFT|INNER|ON|ORDER|BY|GROUP|LIMIT|AND|OR)\b|\b\d+(?:\.\d+)?\b/g;

function highlightCodeHtml(cleanCode, lang) {
  const l = String(lang || '').toLowerCase();
  if (!_HL_LANGS.has(l) || cleanCode.length > 24000) {
    return esc(cleanCode);
  }
  const parts = [];
  let last = 0;
  _HL_TOKEN_RE.lastIndex = 0;
  let m;
  while ((m = _HL_TOKEN_RE.exec(cleanCode)) !== null) {
    if (m.index > last) parts.push(esc(cleanCode.slice(last, m.index)));
    const tok = m[0];
    let cls = 'hl-kw';
    if (tok.startsWith('//') || tok.startsWith('#') || tok.startsWith('/*')) cls = 'hl-cm';
    else if (tok[0] === '"' || tok[0] === "'" || tok[0] === '`') cls = 'hl-str';
    else if (/^\d/.test(tok)) cls = 'hl-num';
    parts.push(`<span class="${cls}">${esc(tok)}</span>`);
    last = m.index + tok.length;
  }
  if (last < cleanCode.length) parts.push(esc(cleanCode.slice(last)));
  return parts.join('');
}

const _WORK_PATH_RE = /^[a-zA-Z0-9._-]+(?:\/[a-zA-Z0-9._-]+)+\.[a-zA-Z0-9]{1,8}(?::\d+(?:-\d+)?)?$/;

function renderInlineMarkdown(raw) {
  let s = esc(raw);
  const inlineCodes = [];
  s = s.replace(/`([^`]+)`/g, (_m, code) => {
    const idx = inlineCodes.length;
    if (_WORK_PATH_RE.test(code)) {
      const cleanPath = code.split(':')[0];
      inlineCodes.push(`<code class="ag-file-code" data-open-file="${cleanPath}" title="Xem file ${cleanPath}">${code}</code>`);
    } else {
      inlineCodes.push(`<code>${code}</code>`);
    }
    return `@@ICODE${idx}@@`;
  });
  // Safe inline images (https://, http://, or local /api/features/ asset)
  s = s.replace(/!\[([^\]]*)\]\(((?:https?:\/\/|\/api\/features\/)[^\s)]+)\)/g, '<img src="$2" alt="$1" loading="lazy">');
  // Clickable workspace file:// links
  s = s.replace(/\[([^\]]+)\]\(file:\/\/(\/[^\s)#]+)(#L[0-9]+(?:-L?[0-9]+)?)?\)/g, (_m, label, fpath, frag) => (
    `<button type="button" class="ag-file-link" data-open-file="${fpath}" data-file-lines="${frag ? frag.slice(1) : ''}" title="${fpath}">${label}</button>`
  ));
  s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
  s = s.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  s = s.replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,!?:;]|$)/g, '$1<em>$2</em>');
  s = s.replace(/@@ICODE(\d+)@@/g, (_m, i) => inlineCodes[Number(i)] || '');
  return s;
}

function wrapMermaidLines(text, maxChars = 28, maxLines = 3) {
  const words = String(text || '').trim().split(/\s+/).filter(Boolean);
  if (!words.length) return [''];
  const lines = [];
  let cur = '';
  for (const w of words) {
    const next = cur ? `${cur} ${w}` : w;
    if (next.length <= maxChars || !cur) {
      cur = next;
    } else {
      lines.push(cur);
      cur = w;
      if (lines.length === maxLines - 1) break;
    }
  }
  if (cur) lines.push(cur);
  // Append remaining words if we hit maxLines early
  const usedCount = lines.join(' ').split(/\s+/).filter(Boolean).length;
  if (usedCount < words.length) {
    const rest = words.slice(usedCount).join(' ');
    const last = `${lines[lines.length - 1]} ${rest}`;
    lines[lines.length - 1] = last.length > maxChars ? `${last.slice(0, maxChars - 1)}…` : last;
  }
  return lines.map((l) => (l.length > maxChars + 4 ? `${l.slice(0, maxChars + 3)}…` : l));
}

let _mermaidRenderSeq = 0;

function renderMermaidFlowchart(rawCode) {
  const rawLines = String(rawCode || '').replace(/\r\n/g, '\n').split('\n');
  let headerIdx = -1;
  let dir = 'LR';
  for (let i = 0; i < rawLines.length; i += 1) {
    const t = rawLines[i].trim();
    if (!t || t.startsWith('%%')) continue;
    const hm = t.match(/^(?:flowchart|graph)\s+(LR|RL|TD|TB)\b/i);
    if (hm) {
      headerIdx = i;
      dir = hm[1].toUpperCase();
    }
    break;
  }
  if (headerIdx < 0) return null;

  const nodes = new Map();
  const edges = [];
  const subgraphs = [];
  const sgStack = [];

  const ensureNode = (id, label, shape) => {
    const cleanId = String(id || '').trim();
    if (!cleanId) return null;
    const curSg = sgStack.length ? sgStack[sgStack.length - 1].id : null;
    if (!nodes.has(cleanId)) {
      nodes.set(cleanId, {
        id: cleanId,
        label: label || cleanId,
        shape: shape || 'rect',
        subgraph: curSg,
        order: nodes.size,
      });
    } else {
      const existing = nodes.get(cleanId);
      if (label && existing.label === existing.id) existing.label = label;
      if (shape && existing.shape === 'rect') existing.shape = shape;
      if (curSg && !existing.subgraph) existing.subgraph = curSg;
    }
    return cleanId;
  };

  const parseNodeToken = (token) => {
    const t = String(token || '').trim();
    if (!t) return null;
    // Match id["label"], id{"label"}, id("label"), id[label], id{label}, id(label), or bare id
    const m = t.match(/^([A-Za-z0-9_.-]+)\s*(?:(\["([^"]*)"\]|\{"([^"]*)"\}|\("([^"]*)"\)|\[([^\]]*)\]|\{([^}]*)\}|\(([^)]*)\)))?$/);
    if (!m) return null;
    const id = m[1];
    const bracket = m[2] || '';
    const label = m[3] ?? m[4] ?? m[5] ?? m[6] ?? m[7] ?? m[8] ?? '';
    let shape = 'rect';
    if (bracket.startsWith('{')) shape = 'diamond';
    else if (bracket.startsWith('(')) shape = 'round';
    return ensureNode(id, label.trim(), shape);
  };

  for (let i = headerIdx + 1; i < rawLines.length; i += 1) {
    const line = rawLines[i].trim();
    if (!line || line.startsWith('%%') || /^(?:classDef|class|style|linkStyle|click)\b/i.test(line)) continue;
    if (/^end$/i.test(line)) {
      if (sgStack.length) sgStack.pop();
      continue;
    }
    const sgMatch = line.match(/^subgraph\s+([A-Za-z0-9_.-]+)\s*\["([^"]+)"\]\s*$/i)
      || line.match(/^subgraph\s+([A-Za-z0-9_.-]+)\s*\[([^\]]+)\]\s*$/i)
      || line.match(/^subgraph\s+"([^"]+)"\s*$/i)
      || line.match(/^subgraph\s+(.+)$/i);
    if (sgMatch) {
      const hasExplicitId = sgMatch.length >= 3 && sgMatch[2] != null;
      const sgId = hasExplicitId ? sgMatch[1] : `sg_${subgraphs.length}`;
      const sgTitle = (hasExplicitId ? sgMatch[2] : sgMatch[1]).trim();
      const sg = { id: sgId, title: sgTitle };
      subgraphs.push(sg);
      sgStack.push(sg);
      continue;
    }

    // Parse chains of edges: NodeA -->|label| NodeB -.-> NodeC
    const edgeRe = /\s*(-?\.->|-->|---)\s*(?:\|(?:"([^"]*)"|([^|]*))\|)?\s*/g;
    if (edgeRe.test(line)) {
      edgeRe.lastIndex = 0;
      const parts = [];
      const ops = [];
      let lastIdx = 0;
      let em;
      while ((em = edgeRe.exec(line)) !== null) {
        parts.push(line.slice(lastIdx, em.index).trim());
        ops.push({
          dashed: em[1].includes('.'),
          label: (em[2] ?? em[3] ?? '').trim(),
        });
        lastIdx = edgeRe.lastIndex;
      }
      parts.push(line.slice(lastIdx).trim());
      for (let p = 0; p < ops.length; p += 1) {
        const fromId = parseNodeToken(parts[p]);
        const toId = parseNodeToken(parts[p + 1]);
        if (fromId && toId) {
          edges.push({ from: fromId, to: toId, dashed: ops[p].dashed, label: ops[p].label });
        }
      }
      continue;
    }

    parseNodeToken(line);
  }

  if (!nodes.size) return null;

  const nodeList = Array.from(nodes.values());
  const inDeg = new Map(nodeList.map((n) => [n.id, 0]));
  const adj = new Map(nodeList.map((n) => [n.id, []]));
  for (const e of edges) {
    if (adj.has(e.from) && inDeg.has(e.to)) {
      adj.get(e.from).push(e.to);
      inDeg.set(e.to, inDeg.get(e.to) + 1);
    }
  }

  const depth = new Map();
  const queue = [];
  for (const n of nodeList) {
    if (inDeg.get(n.id) === 0) {
      depth.set(n.id, 0);
      queue.push(n.id);
    }
  }
  if (!queue.length) {
    depth.set(nodeList[0].id, 0);
    queue.push(nodeList[0].id);
  }
  let guard = 0;
  while (queue.length && guard < nodeList.length * 10) {
    guard += 1;
    const cur = queue.shift();
    const curD = depth.get(cur) || 0;
    for (const nxt of adj.get(cur) || []) {
      const nextD = curD + 1;
      if (!depth.has(nxt) || (depth.get(nxt) < nextD && nextD <= nodeList.length)) {
        depth.set(nxt, nextD);
        queue.push(nxt);
      }
    }
  }
  nodeList.forEach((n) => {
    if (!depth.has(n.id)) depth.set(n.id, 0);
  });

  // Group into layers
  const layers = new Map();
  let maxLayer = 0;
  for (const n of nodeList) {
    const d = depth.get(n.id) || 0;
    if (d > maxLayer) maxLayer = d;
    if (!layers.has(d)) layers.set(d, []);
    layers.get(d).push(n);
  }

  const isVertical = dir === 'TD' || dir === 'TB';
  const boxW = 204;
  const boxH = 62;
  const gapMain = isVertical ? 54 : 74;
  const gapCross = isVertical ? 34 : 26;
  const padX = 28;
  const padY = 38;

  const maxCross = Math.max(1, ...Array.from(layers.values()).map((arr) => arr.length));
  const pos = new Map();
  for (const [l, arr] of layers.entries()) {
    arr.sort((a, b) => {
      const sa = a.subgraph || '';
      const sb = b.subgraph || '';
      if (sa !== sb) return sa.localeCompare(sb);
      return a.order - b.order;
    });
    const effL = dir === 'RL' ? (maxLayer - l) : l;
    if (isVertical) {
      const rowW = arr.length * boxW + (arr.length - 1) * gapCross;
      const totalW = maxCross * boxW + (maxCross - 1) * gapCross;
      const startX = padX + (totalW - rowW) / 2;
      arr.forEach((n, idx) => {
        pos.set(n.id, { x: startX + idx * (boxW + gapCross), y: padY + effL * (boxH + gapMain), layer: effL });
      });
    } else {
      const colH = arr.length * boxH + (arr.length - 1) * gapCross;
      const totalH = maxCross * boxH + (maxCross - 1) * gapCross;
      const startY = padY + (totalH - colH) / 2;
      arr.forEach((n, idx) => {
        pos.set(n.id, { x: padX + effL * (boxW + gapMain), y: startY + idx * (boxH + gapCross), layer: effL });
      });
    }
  }

  const svgW = isVertical
    ? maxCross * boxW + (maxCross - 1) * gapCross + padX * 2
    : (maxLayer + 1) * boxW + maxLayer * gapMain + padX * 2;
  let svgH = isVertical
    ? (maxLayer + 1) * boxH + maxLayer * gapMain + padY * 2
    : maxCross * boxH + (maxCross - 1) * gapCross + padY * 2;

  // Subgraph boxes
  let sgSvg = '';
  for (const sg of subgraphs) {
    const members = nodeList.filter((n) => n.subgraph === sg.id && pos.has(n.id));
    if (!members.length) continue;
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const m of members) {
      const p = pos.get(m.id);
      if (p.x < minX) minX = p.x;
      if (p.y < minY) minY = p.y;
      if (p.x + boxW > maxX) maxX = p.x + boxW;
      if (p.y + boxH > maxY) maxY = p.y + boxH;
    }
    const rx = minX - 14;
    const ry = minY - 26;
    const rw = (maxX - minX) + 28;
    const rh = (maxY - minY) + 40;
    if (ry + rh + 14 > svgH) svgH = ry + rh + 14;
    sgSvg += `
      <g class="sf-mm-sg">
        <rect x="${rx}" y="${ry}" width="${rw}" height="${rh}" rx="10" fill="var(--surface-subtle, rgba(127,127,127,.06))" stroke="var(--border)" stroke-width="1" stroke-dasharray="4,3"/>
        <text x="${rx + 10}" y="${ry + 16}" fill="var(--muted)" font-size="10.5" font-weight="600">${esc(sg.title.length > 42 ? `${sg.title.slice(0, 41)}…` : sg.title)}</text>
      </g>`;
  }

  // Edges
  const arrowId = `sf-mm-arrow-${++_mermaidRenderSeq}`;
  let backIdx = 0;
  let edgesSvg = '';
  for (const e of edges) {
    const p1 = pos.get(e.from);
    const p2 = pos.get(e.to);
    if (!p1 || !p2) continue;
    const dashAttr = e.dashed ? ' stroke-dasharray="5,4"' : '';
    const isBack = isVertical ? p2.layer <= p1.layer : p2.layer <= p1.layer;
    let pathD = '';
    let lx = 0;
    let ly = 0;
    if (isVertical) {
      if (isBack) {
        const sx = p1.x + boxW, sy = p1.y + boxH / 2;
        const ex = p2.x + boxW, ey = p2.y + boxH / 2;
        const cx = Math.max(sx, ex) + 34 + backIdx * 16;
        backIdx += 1;
        pathD = `M ${sx} ${sy} C ${cx} ${sy}, ${cx} ${ey}, ${ex} ${ey}`;
        lx = cx - 6;
        ly = (sy + ey) / 2;
      } else {
        const sx = p1.x + boxW / 2, sy = p1.y + boxH;
        const ex = p2.x + boxW / 2, ey = p2.y;
        const cy = (sy + ey) / 2;
        pathD = `M ${sx} ${sy} C ${sx} ${cy}, ${ex} ${cy}, ${ex} ${ey}`;
        lx = (sx + ex) / 2;
        ly = cy;
      }
    } else if (isBack) {
      const sx = p1.x + boxW / 2, sy = p1.y + boxH;
      const ex = p2.x + boxW / 2, ey = p2.y + boxH;
      const cy = Math.max(sy, ey) + 34 + backIdx * 18;
      backIdx += 1;
      if (cy + 20 > svgH) svgH = cy + 20;
      pathD = `M ${sx} ${sy} C ${sx} ${cy}, ${ex} ${cy}, ${ex} ${ey}`;
      lx = (sx + ex) / 2;
      ly = cy - 4;
    } else {
      const sx = p1.x + boxW, sy = p1.y + boxH / 2;
      const ex = p2.x, ey = p2.y + boxH / 2;
      const cx1 = sx + (ex - sx) * 0.45;
      const cx2 = ex - (ex - sx) * 0.45;
      pathD = `M ${sx} ${sy} C ${cx1} ${sy}, ${cx2} ${ey}, ${ex} ${ey}`;
      lx = (sx + ex) / 2;
      ly = (sy + ey) / 2 - 4;
    }
    const stroke = e.dashed ? 'var(--muted)' : 'var(--node-edge, #6e7681)';
    edgesSvg += `<path d="${pathD}" fill="none" stroke="${stroke}" stroke-width="1.5"${dashAttr} marker-end="url(#${arrowId})"/>`;
    if (e.label) {
      const lbl = e.label.length > 32 ? `${e.label.slice(0, 31)}…` : e.label;
      const pw = Math.min(180, lbl.length * 6 + 14);
      edgesSvg += `
        <rect x="${lx - pw / 2}" y="${ly - 10}" width="${pw}" height="18" rx="4" fill="var(--bg2)" stroke="var(--border)" stroke-width="0.9"/>
        <text x="${lx}" y="${ly + 2.5}" text-anchor="middle" fill="var(--muted)" font-size="9.5">${esc(lbl)}</text>`;
    }
  }

  // Nodes
  let nodesSvg = '';
  for (const n of nodeList) {
    const p = pos.get(n.id);
    if (!p) continue;
    const lines = wrapMermaidLines(n.label, 26, 3);
    const lineH = 14;
    const startTextY = p.y + (boxH - (lines.length - 1) * lineH) / 2 + 4;
    const textEls = lines.map((l, idx) =>
      `<text x="${p.x + boxW / 2}" y="${startTextY + idx * lineH}" text-anchor="middle" fill="var(--text)" font-size="11" font-weight="500">${esc(l)}</text>`
    ).join('');
    if (n.shape === 'diamond') {
      const cx = p.x + boxW / 2, cy = p.y + boxH / 2;
      nodesSvg += `
        <g>
          <polygon points="${cx},${p.y - 4} ${p.x + boxW + 4},${cy} ${cx},${p.y + boxH + 4} ${p.x - 4},${cy}" fill="var(--node-fill, var(--bg2))" stroke="var(--accent)" stroke-width="1.4"/>
          ${textEls}
        </g>`;
    } else {
      const rx = n.shape === 'round' ? 18 : 8;
      nodesSvg += `
        <g>
          <rect x="${p.x}" y="${p.y}" width="${boxW}" height="${boxH}" rx="${rx}" fill="var(--node-fill, var(--bg2))" stroke="var(--border)" stroke-width="1.3"/>
          ${textEls}
        </g>`;
    }
  }

  return `
    <div class="sf-mermaid-card" style="background:var(--stage-bg,var(--bg));border:1px solid var(--border);border-radius:8px;margin:12px 0;overflow:hidden">
      <div style="display:flex;align-items:center;justify-content:space-between;padding:6px 12px;border-bottom:1px solid var(--border);background:var(--bg2);font-size:10.5px;color:var(--muted);text-transform:uppercase;letter-spacing:.5px;font-weight:600">
        <span>Mermaid Flowchart (${esc(dir)})</span>
        <span>${nodeList.length} nodes · ${edges.length} edges</span>
      </div>
      <div style="overflow-x:auto;padding:12px">
        <svg width="${svgW}" height="${svgH}" viewBox="0 0 ${svgW} ${svgH}" style="display:block;min-width:${Math.min(svgW, 560)}px">
          <defs>
            <marker id="${arrowId}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
              <path d="M 0 1 L 10 5 L 0 9 z" fill="var(--node-edge, #6e7681)"/>
            </marker>
          </defs>
          ${sgSvg}
          ${edgesSvg}
          ${nodesSvg}
        </svg>
      </div>
    </div>`;
}

const _MD_LRU_MAX = 200;
const _MD_LRU_CACHE = new Map();

export function renderMarkdown(rawText, { isStreaming = false } = {}) {
  const text = String(rawText ?? '').replace(/\r\n/g, '\n');
  if (!text.trim()) return '';
  if (!isStreaming) {
    const hit = _MD_LRU_CACHE.get(text);
    if (hit !== undefined) {
      _MD_LRU_CACHE.delete(text);
      _MD_LRU_CACHE.set(text, hit);
      return hit;
    }
  }

  // Extract fenced code blocks first so their contents stay untouched
  const codeBlocks = [];
  let withPlaceholders = text.replace(/```([a-zA-Z0-9_+-]*)\n?([\s\S]*?)```/g, (_m, lang, code) => {
    const idx = codeBlocks.length;
    const cleanLang = (lang || 'text').trim();
    const cleanCode = code.replace(/\n$/, '');
    if (cleanLang.toLowerCase() === 'mermaid') {
      const mmHtml = renderMermaidFlowchart(cleanCode);
      if (mmHtml) {
        codeBlocks.push(mmHtml);
        return `\n@@CODEBLOCK${idx}@@\n`;
      }
    }
    if (isVisualFenceLang(cleanLang)) {
      const vizHtml = renderVisualFence(cleanLang, cleanCode);
      if (vizHtml) {
        codeBlocks.push(vizHtml);
        return `\n@@CODEBLOCK${idx}@@\n`;
      }
    }
    codeBlocks.push(
      `<div class="ag-code-wrap">` +
        `<div class="ag-code-head"><span>${esc(cleanLang)}</span><button type="button" class="ag-code-copy" data-copy-code="${idx}">Copy</button></div>` +
        `<pre><code>${highlightCodeHtml(cleanCode, cleanLang)}</code></pre>` +
      `</div>`
    );
    return `\n@@CODEBLOCK${idx}@@\n`;
  });

  // While streaming, convert an unclosed trailing visual block into a smooth skeleton card
  if (isStreaming) {
    withPlaceholders = withPlaceholders.replace(
      /```(sf-viz|sf-slide|sf-report|sf-deck|sf-chart|sf-table|sf-kpi)\b[^\n]*\n?([\s\S]*)$/i,
      (_m, lang, partial) => {
        const idx = codeBlocks.length;
        codeBlocks.push(renderStreamingVisualPlaceholder(lang, partial));
        return `\n@@CODEBLOCK${idx}@@\n`;
      },
    );
  }

  const lines = withPlaceholders.split('\n');
  const out = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) {
      i += 1;
      continue;
    }

    const cbMatch = trimmed.match(/^@@CODEBLOCK(\d+)@@$/);
    if (cbMatch) {
      out.push(codeBlocks[Number(cbMatch[1])] || '');
      i += 1;
      continue;
    }

    if (/^---+$/.test(trimmed) || /^\*\*\*+$/.test(trimmed)) {
      out.push('<hr>');
      i += 1;
      continue;
    }

    const hMatch = trimmed.match(/^(#{1,4})\s+(.*)$/);
    if (hMatch) {
      const lvl = hMatch[1].length;
      out.push(`<h${lvl}>${renderInlineMarkdown(hMatch[2])}</h${lvl}>`);
      i += 1;
      continue;
    }

    // Markdown table
    if (trimmed.startsWith('|') && i + 1 < lines.length && /^\|?[\s:-]+\|/.test(lines[i + 1].trim())) {
      const parseCells = (row) => row.trim().replace(/^\||\|$/g, '').split('|').map((c) => c.trim());
      const headers = parseCells(lines[i]);
      i += 2;
      const bodyRows = [];
      while (i < lines.length && lines[i].trim().startsWith('|')) {
        bodyRows.push(parseCells(lines[i]));
        i += 1;
      }
      out.push(
        `<div style="overflow-x:auto"><table><thead><tr>${headers.map((h) => `<th>${renderInlineMarkdown(h)}</th>`).join('')}</tr></thead>` +
        `<tbody>${bodyRows.map((r) => `<tr>${r.map((c) => `<td>${renderInlineMarkdown(c)}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`
      );
      continue;
    }

    // Blockquote
    if (trimmed.startsWith('>')) {
      const qLines = [];
      while (i < lines.length && lines[i].trim().startsWith('>')) {
        qLines.push(lines[i].trim().replace(/^>\s?/, ''));
        i += 1;
      }
      out.push(`<blockquote>${qLines.map((l) => renderInlineMarkdown(l)).join('<br>')}</blockquote>`);
      continue;
    }

    // Unordered list (including GFM task checkboxes `- [x]` / `- [ ]`)
    if (/^[-*•]\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^[-*•]\s+/.test(lines[i].trim())) {
        const body = lines[i].trim().replace(/^[-*•]\s+/, '');
        const taskM = body.match(/^\[([ xX])\]\s+(.*)$/);
        if (taskM) {
          const checked = taskM[1].toLowerCase() === 'x';
          items.push(`<li class="ag-task-item"><input type="checkbox" disabled ${checked ? 'checked' : ''}><span>${renderInlineMarkdown(taskM[2])}</span></li>`);
        } else {
          items.push(`<li>${renderInlineMarkdown(body)}</li>`);
        }
        i += 1;
      }
      out.push(`<ul>${items.join('')}</ul>`);
      continue;
    }

    // Ordered list
    if (/^\d+\.\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
        items.push(`<li>${renderInlineMarkdown(lines[i].trim().replace(/^\d+\.\s+/, ''))}</li>`);
        i += 1;
      }
      out.push(`<ol>${items.join('')}</ol>`);
      continue;
    }

    // Paragraph
    const pLines = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^(#{1,4}\s+|[-*•]\s+|\d+\.\s+|>|@@CODEBLOCK\d+@@$|---+$|\*\*\*+$)/.test(lines[i].trim())
    ) {
      pLines.push(renderInlineMarkdown(lines[i]));
      i += 1;
    }
    out.push(`<p>${pLines.join('<br>')}</p>`);
  }

  const htmlOut = out.join('');
  if (!isStreaming && text.length <= 200000) {
    if (_MD_LRU_CACHE.size >= _MD_LRU_MAX) {
      _MD_LRU_CACHE.delete(_MD_LRU_CACHE.keys().next().value);
    }
    _MD_LRU_CACHE.set(text, htmlOut);
  }
  return htmlOut;
}

// ── In-App File Preview Modal (via /api/read-file) ───────────────────

function ensureFileModal() {
  let modal = document.getElementById('ag-file-preview-modal');
  if (modal) return modal;
  modal = document.createElement('div');
  modal.id = 'ag-file-preview-modal';
  modal.className = 'modal-overlay';
  modal.innerHTML = `
    <div class="modal" style="width:820px;max-width:95vw;max-height:86vh;display:flex;flex-direction:column">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:10px">
        <h3 style="margin:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">📄 <span id="ag-file-modal-title" class="mono" style="color:var(--accent)"></span></h3>
        <button type="button" class="btn btn-xs" id="ag-file-modal-close">✕</button>
      </div>
      <div id="ag-file-modal-body" style="overflow:auto;font-size:12px;line-height:1.5"></div>
    </div>
  `;
  modal.addEventListener('click', (e) => {
    if (e.target === modal) modal.classList.remove('show');
  });
  modal.querySelector('#ag-file-modal-close')?.addEventListener('click', () => modal.classList.remove('show'));
  document.body.appendChild(modal);
  return modal;
}

async function openFilePreviewModal(pathHint, projectObj) {
  if (!pathHint) return;
  let targetPath = String(pathHint).trim();
  if (!targetPath.startsWith('/') && projectObj?.path) {
    const base = String(projectObj.path).replace(/\/+$/, '');
    targetPath = `${base}/${targetPath.replace(/^\/+/, '')}`;
  }
  const modal = ensureFileModal();
  const titleEl = modal.querySelector('#ag-file-modal-title');
  const bodyEl = modal.querySelector('#ag-file-modal-body');
  if (titleEl) titleEl.textContent = pathHint;
  if (bodyEl) bodyEl.innerHTML = '<div class="loading">Loading file...</div>';
  modal.classList.add('show');

  try {
    const { data } = await apiJson(`/api/read-file?path=${encodeURIComponent(targetPath)}`);
    if (!data || data.error || data.ok === false) {
      if (bodyEl) bodyEl.innerHTML = `<div style="color:var(--red)">❌ ${esc(data?.error || 'Cannot read file')}</div>`;
      return;
    }
    const content = String(data.content ?? '');
    const ext = targetPath.split('.').pop()?.toLowerCase() || 'text';
    if (bodyEl) {
      bodyEl.innerHTML = `
        <div class="mono" style="font-size:10.5px;color:var(--muted);margin-bottom:6px">${esc(data.path || targetPath)} · ${content.split('\n').length} lines</div>
        <pre style="margin:0;padding:10px 12px;border-radius:8px;border:1px solid var(--border);background:var(--bg);overflow:auto;max-height:66vh;font-size:11.5px;line-height:1.5"><code>${highlightCodeHtml(content.slice(0, 120000), ext)}</code></pre>
      `;
    }
  } catch (err) {
    if (bodyEl) bodyEl.innerHTML = `<div style="color:var(--red)">❌ ${esc(err.message)}</div>`;
  }
}

// ── Main Antigravity Chat Workspace Component ─────────────────────────

const _PREFS_KEY = 'sf_agent_chat_prefs_v1';
const _SEEN_KEY = 'sf_agent_chat_seen_v1';

function _loadSeenStore() {
  try {
    const raw = localStorage.getItem(_SEEN_KEY);
    if (!raw) return { baselineAt: '', seenByConv: {} };
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') return { baselineAt: '', seenByConv: {} };
    return {
      baselineAt: typeof parsed.baselineAt === 'string' ? parsed.baselineAt : '',
      seenByConv: (parsed.seenByConv && typeof parsed.seenByConv === 'object') ? parsed.seenByConv : {},
    };
  } catch (_) {
    return { baselineAt: '', seenByConv: {} };
  }
}

function _saveSeenStore(store) {
  try {
    const entries = Object.entries(store.seenByConv || {})
      .filter(([, ts]) => typeof ts === 'string' && ts)
      .sort((a, b) => String(b[1]).localeCompare(String(a[1])))
      .slice(0, 300);
    localStorage.setItem(_SEEN_KEY, JSON.stringify({
      baselineAt: store.baselineAt || '',
      seenByConv: Object.fromEntries(entries),
    }));
  } catch (_) {}
}

function _maxIso(a, b) {
  const sa = String(a || '');
  const sb = String(b || '');
  if (!sa) return sb;
  if (!sb) return sa;
  return sa >= sb ? sa : sb;
}

const _SEEN_STORE = _loadSeenStore();

function _loadSavedPrefs() {
  try {
    const raw = localStorage.getItem(_PREFS_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch (_) {
    return {};
  }
}

function _savePrefs(persist) {
  try {
    localStorage.setItem(_PREFS_KEY, JSON.stringify({
      activeConvId: persist.activeConvId || null,
      selectedProject: persist.selectedProject || '',
      selectedAdapter: persist.selectedAdapter || '',
      modelsByAdapter: persist.modelsByAdapter || {},
      selectedMode: normalizeChatMode(persist.selectedMode),
      planEngine: normalizePlanEngine(persist.planEngine),
      goalMaxIterations: Number(persist.goalMaxIterations || 5),
      planningConfig: persist.planningConfig || null,
      threadsCollapsed: Boolean(persist.threadsCollapsed),
      visualByProject: persist.visualByProject || {},
    }));
  } catch (_) {}
}

const _savedPrefs = _loadSavedPrefs();
const _UI_PERSIST = {
  activeConvId: _savedPrefs.activeConvId || null,
  selectedProject: _savedPrefs.selectedProject || '',
  selectedAdapter: _savedPrefs.selectedAdapter || '',
  modelsByAdapter: (_savedPrefs.modelsByAdapter && typeof _savedPrefs.modelsByAdapter === 'object') ? _savedPrefs.modelsByAdapter : {},
  selectedMode: normalizeChatMode(_savedPrefs.selectedMode) === 'review' ? 'review' : 'auto',
  planEngine: normalizePlanEngine(_savedPrefs.planEngine),
  goalMaxIterations: Math.max(1, Math.min(10, Number(_savedPrefs.goalMaxIterations || 5) || 5)),
  planningConfig: _savedPrefs.planningConfig || null,
  threadsCollapsed: Boolean(_savedPrefs.threadsCollapsed),
  visualByProject: (_savedPrefs.visualByProject && typeof _savedPrefs.visualByProject === 'object') ? _savedPrefs.visualByProject : {},
  expandedProjects: new Set(),
};

function isVisualEnabledForProject(slug) {
  const key = String(slug || FACTORY_PROJECT_SLUG);
  if (Object.prototype.hasOwnProperty.call(_UI_PERSIST.visualByProject, key)) {
    return Boolean(_UI_PERSIST.visualByProject[key]);
  }
  return true;
}

const _MODEL_PREFIX_RE = /^(?:cx|openai|anthropic|google|deepseek|qwen|meta-llama|x-ai|xai|mistralai|groq|openrouter)\//i;
const _MODEL_SUFFIX_RE = /(?:\[\d+[km]\]|-(?:auto-review|review|xhigh|high|medium|med|low|minimal|latest|preview|exp))+$/i;
const _SKIP_AUTO_MODEL_RE = /(?:^|\/)(?:auto$|codex-auto-review$)|(?:auto-review|-review)$/i;
const _BIG_TASK_RE = /(?:kiến\s*trúc|thiết\s*kế|phân\s*quyền|viết\s*lại|toàn\s*bộ\s*hệ\s*thống|kế\s*hoạch\s*lớn|nâng\s*cấp\s*lớn|tối\s*ưu\s*kiến\s*trúc|\b(?:architecture|architect|redesign|refactor|migration|migrate|rewrite|multi-module)\b)/i;

function modelVariantKey(adapterId, model) {
  const aid = String(adapterId || '').trim().toLowerCase();
  const raw = String(model || '').trim().toLowerCase();
  if (!raw || raw === '(default)') return aid ? `adapter:${aid}` : '';
  const cleaned = raw.replace(_MODEL_PREFIX_RE, '').replace(_MODEL_SUFFIX_RE, '').replace(/^[-_/]+|[-_/]+$/g, '');
  return cleaned || raw;
}

function modelProviderFamily(adapterId, model) {
  const v = modelVariantKey(adapterId, model);
  const aid = String(adapterId || '').trim().toLowerCase();
  if (!v || v.startsWith('adapter:')) {
    if (aid.includes('claude') || aid.includes('anthropic')) return 'anthropic';
    if (aid.includes('codex') || aid.includes('openai') || aid.includes('9router')) return 'openai';
    if (aid.includes('gemini') || aid.includes('agy')) return 'gemini';
    if (aid.includes('deepseek')) return 'deepseek';
    if (aid.includes('xai') || aid.includes('grok')) return 'xai';
    return aid || 'unknown';
  }
  if (/^(?:gpt|o1|o3|o4|codex)/.test(v)) return 'openai';
  if (/^(?:claude|sonnet|opus|haiku)/.test(v)) return 'anthropic';
  if (v.startsWith('gemini')) return 'gemini';
  if (v.startsWith('deepseek')) return 'deepseek';
  if (v.startsWith('grok')) return 'xai';
  if (v.startsWith('qwen')) return 'qwen';
  if (v.startsWith('llama')) return 'llama';
  return v;
}

function hasBigTaskSignal(text) {
  const t = String(text || '').trim();
  return t.length >= 32 && !t.startsWith('/') && _BIG_TASK_RE.test(t);
}

export async function renderAntigravityChat(
  container,
  {
    fixedProjectSlug = null,
    initialConvId = null,
    initialDraft = '',
    initialAdapterId = '',
    workspaceDock = false,
    showDashboardOverview = false,
    onOpenFile = null,
    onConvChange = null,
    onAdaptersReady = null,
    getActiveFile = null,
  } = {},
) {
  if (!container) return;
  // Clean up any previous mounted chat instance (prevents SSE/timer leaks & dual-closure races)
  if (typeof container._agCleanup === 'function') {
    try { container._agCleanup(); } catch (_) {}
    container._agCleanup = null;
  }
  const mountGen = (container._agMountGen || 0) + 1;
  container._agMountGen = mountGen;
  let mountDisposed = false;
  let innerCleanup = null;
  const cleanup = () => {
    mountDisposed = true;
    if (typeof innerCleanup === 'function') {
      try { innerCleanup(); } catch (_) {}
    }
  };
  // Register cleanup BEFORE the first await so navigating away/re-mounting mid-await aborts cleanly
  container._agCleanup = cleanup;
  const isStaleMount = () => mountDisposed || container._agMountGen !== mountGen || !container.isConnected;

  const isEmbedded = Boolean(fixedProjectSlug) && !workspaceDock;
  const isUnifiedHome = Boolean(showDashboardOverview) && !fixedProjectSlug && !workspaceDock;

  container.innerHTML = `<div class="ag-shell ${isEmbedded ? 'ag-embedded' : ''} ${workspaceDock ? 'ag-workspace-dock' : ''}" style="align-items:center;justify-content:center"><div class="loading"><span class="spinner"></span> ${isUnifiedHome ? 'Loading Dashboard &amp; Agent Chat...' : 'Loading Agent Chat...'}</div></div>`;

  async function fetchDashboardSummary() {
    const res = await apiJson('/api/dashboard/summary').catch(() => ({ status: 0, data: null }));
    if (res.data && res.data.ok) return res.data;
    // Graceful fallback if running against a server instance not yet restarted
    const [stR, cpR, kpiR, fndR] = await Promise.all([
      apiJson('/api/storage/summary').catch(() => ({ data: null })),
      apiJson('/api/control-plane/status').catch(() => ({ data: null })),
      apiJson('/api/kpi/summary').catch(() => ({ data: null })),
      apiJson('/api/findings?status=open&limit=30').catch(() => ({ data: null })),
    ]);
    const st = cpR.data || {};
    const gov = st.governor || {};
    const sg = st.sandbox_gate || {};
    const tot = (kpiR.data && kpiR.data.totals) || {};
    const findings = (fndR.data && fndR.data.ok && Array.isArray(fndR.data.findings)) ? fndR.data.findings : [];
    return {
      ok: true,
      storage: stR.data || {},
      control_plane: st.ok
        ? {
            ok: true,
            ram_available_mb: gov.ram_available_mb,
            warn_available_ram_mb: gov.warn_available_ram_mb ?? 4096,
            min_available_ram_mb: gov.min_available_ram_mb ?? 4096,
            ram_pressure_level: gov.ram_pressure_level || 'normal',
            admitted_concurrency: gov.admitted_concurrency !== undefined ? gov.admitted_concurrency : null,
            admitted_background_concurrency: gov.admitted_background_concurrency !== undefined ? gov.admitted_background_concurrency : null,
            available_background_slots: gov.available_background_slots !== undefined ? gov.available_background_slots : null,
            active_interactive_slots: Number(gov.active_interactive_slots || 0),
            active_background_slots: Number(gov.active_background_slots || 0),
            planning_extra_allowed: gov.planning_extra_allowed !== false,
            pending_background_runs: Number(gov.pending_background_runs || 0),
            governor_reasons: Array.isArray(gov.reasons) ? gov.reasons : [],
            unlimited_concurrency: Boolean(
              gov.unlimited_concurrency || gov.admitted_concurrency == null || Number(gov.admitted_concurrency) < 0
            ),
            sandbox_verified: Boolean(sg.sandbox_verified),
            active_runs: Number(st.active_runs || 0),
            live_runs: Array.isArray(st.live_runs) ? st.live_runs : [],
            all_runs_count: Number(tot.all_runs_count || 0),
            all_runs_tokens: Number(tot.all_runs_tokens || 0),
            open_findings_count: findings.length,
            open_findings: findings.slice(0, 8),
          }
        : { ok: false },
    };
  }

  const [projRes, capsRes, aiCliRes, convRes, dashData] = await Promise.all([
    apiJson('/api/projects'),
    apiJson('/api/adapters/capabilities'),
    apiJson('/api/ai-cli?include_runs=0').catch(() => ({ status: 0, data: null })),
    fixedProjectSlug
      ? apiJson(`/api/projects/${encodeURIComponent(fixedProjectSlug)}/conversations?limit=100`)
      : apiJson('/api/conversations?limit=250'),
    isUnifiedHome ? fetchDashboardSummary() : Promise.resolve(null),
  ]);
  if (isStaleMount()) return;

  let dashboardSummary = (dashData && dashData.ok) ? dashData : null;

  function buildProjectRegistry(rawProjects, summaryObj) {
    const rawList = Array.isArray(rawProjects) ? rawProjects : [];
    const statusRank = { active: 1, paused: 2, archived: 3 };
    const sortedSub = rawList
      .filter((p) => p && p.name && p.name !== FACTORY_PROJECT_SLUG)
      .slice()
      .sort((a, b) => {
        const pa = a.pinned ? 0 : 1;
        const pb = b.pinned ? 0 : 1;
        if (pa !== pb) return pa - pb;
        if (pa === 0) {
          const oa = Number(a.pin_order ?? 999);
          const ob = Number(b.pin_order ?? 999);
          if (oa !== ob) return oa - ob;
        }
        const ra = statusRank[a.status] || 4;
        const rb = statusRank[b.status] || 4;
        if (ra !== rb) return ra - rb;
        return String(a.name).localeCompare(String(b.name));
      });
    if (fixedProjectSlug) {
      syncProjectDisplayNames(rawList);
      return rawList;
    }
    const factoryMeta = (summaryObj && summaryObj.factory) || {
      name: FACTORY_PROJECT_SLUG,
      display_name: 'SoftwareFactory',
      status: 'active',
      category: 'factory',
      path: '',
      description: 'SoftwareFactory Root — quản trị toàn bộ hệ thống & các project',
      pinned: true,
      pin_order: 1,
      is_factory: true,
      git_branch: 'main',
      git_dirty: 0,
    };
    const registry = [
      { ...factoryMeta, name: FACTORY_PROJECT_SLUG, display_name: factoryMeta.display_name || 'SoftwareFactory', pinned: true, pin_order: 1, is_factory: true },
      ...sortedSub,
    ];
    syncProjectDisplayNames(registry);
    return registry;
  }

  let projectList = buildProjectRegistry(projRes.data, dashboardSummary);
  let projectMap = new Map(projectList.map((p) => [p.name, p]));
  function isPinnedProject(slug) {
    if (!slug) return false;
    if (slug === FACTORY_PROJECT_SLUG) return true;
    return Boolean(projectMap.get(slug)?.pinned);
  }
  function pinnedOrderOf(slug) {
    if (slug === FACTORY_PROJECT_SLUG) return 1;
    const p = projectMap.get(slug);
    return p?.pinned ? Number(p.pin_order ?? 999) : 9999;
  }
  const verifiedAdapters = ((capsRes.data && capsRes.data.adapters) || [])
    .filter((a) => Number(a.production_enabled) === 1)
    .sort((a, b) => {
      const score = (r) =>
        (Number(r.supports_readonly) ? 250 : 0) +
        (Number(r.supports_structured_out) ? 100 : 0) +
        (Number(r.supports_usage_metrics) ? 50 : 0) +
        (Number(r.supports_native_resume) ? 25 : 0);
      const diff = score(b) - score(a);
      return diff !== 0 ? diff : String(a.adapter_id || '').localeCompare(String(b.adapter_id || ''));
    });
  const verifiedAdapterIds = new Set(verifiedAdapters.map((a) => a.adapter_id));
  const rawCliList = (aiCliRes.data && aiCliRes.data.adapters) || [];
  syncDynamicAdapterMeta(rawCliList);
  let cliAdaptersMap = new Map(rawCliList.map((a) => [a.id, a]));
  // Match backend select_adapter() so Auto (...) never displays an unverified adapter
  const defaultCliAdapterId = (verifiedAdapters[0] && verifiedAdapters[0].adapter_id) || '';
  if (_UI_PERSIST.selectedAdapter && !verifiedAdapterIds.has(_UI_PERSIST.selectedAdapter)) {
    _UI_PERSIST.selectedAdapter = '';
  }
  const hostName = (convRes.data && convRes.data.host) || (aiCliRes.data && aiCliRes.data.summary?.host) || 'Mac mini M4';

  let initialConvs = (convRes.data && convRes.data.ok && convRes.data.conversations) || [];
  if (!fixedProjectSlug && (!convRes.data || !convRes.data.ok) && projectList.length) {
    const fallbackResults = await Promise.all(
      projectList.slice(0, 12).map((p) =>
        apiJson(`/api/projects/${encodeURIComponent(p.name)}/conversations?limit=20`)
          .then((r) => ((r.data && r.data.conversations) || []).map((c) => ({ ...c, project_slug: p.name })))
          .catch(() => [])
      )
    );
    initialConvs = fallbackResults.flat().sort((a, b) => String(b.updated_at || '').localeCompare(String(a.updated_at || '')));
    if (isStaleMount()) return;
  }

  const requestedConvId = initialConvId && initialConvId !== '__new__' ? String(initialConvId) : null;
  const defaultThreadsCollapsed = workspaceDock
    ? true
    : (isEmbedded
      ? false
      : (isUnifiedHome
        ? (_savedPrefs.threadsCollapsed !== undefined ? Boolean(_UI_PERSIST.threadsCollapsed) : true)
        : Boolean(_UI_PERSIST.threadsCollapsed || window.innerWidth <= 900)));

  const state = {
    conversations: initialConvs,
    selectedProject:
      fixedProjectSlug ||
      (isUnifiedHome
        ? FACTORY_PROJECT_SLUG
        : (_UI_PERSIST.selectedProject && projectMap.has(_UI_PERSIST.selectedProject)
          ? _UI_PERSIST.selectedProject
          : FACTORY_PROJECT_SLUG)),
    activeConvId: workspaceDock
      ? (initialConvId === '__new__' ? null : (requestedConvId && initialConvs.some((c) => c.id === requestedConvId) ? requestedConvId : null))
      : (fixedProjectSlug
        ? null
        : (isUnifiedHome ? (requestedConvId || null) : (requestedConvId || _UI_PERSIST.activeConvId))),
    activeDetail: null,
    viewGeneration: 0,
    draftsByThread: new Map(),
    selectedAdapter: workspaceDock
      ? (initialAdapterId && verifiedAdapterIds.has(initialAdapterId) ? initialAdapterId : (_UI_PERSIST.selectedAdapter || defaultCliAdapterId || ''))
      : (_UI_PERSIST.selectedAdapter || ''),
    selectedModel: '',
    selectedMode: normalizeChatMode(_UI_PERSIST.selectedMode),
    workflowMode: '',
    planAutoExecute: false, // One explicit grant per multi-agent Plan turn, never restored.
    planEngine: normalizePlanEngine(_UI_PERSIST.planEngine),
    goalConfig: {
      maxIterations: _UI_PERSIST.goalMaxIterations || 5,
      successCriteria: '',
    },
    unreadCompletedConvs: new Set(),
    planningConfig: null,
    planningPanelOpen: false,
    composerPopover: '',
    escalateDismissed: false,
    expandedTraces: new Set(),
    liveDetailsOpen: false,
    didAutoSyncModels: false,
    searchOpen: false,
    searchQuery: '',
    dockViewAll: false,
    dockSearch: '',
    dockPopover: '',
    threadsCollapsed: defaultThreadsCollapsed,
    isSending: false,
    isCancelling: false,
    activeJob: null,
    runningJobsByConv: new Map(Object.entries((convRes.data && convRes.data.active_jobs_by_conv) || {})),
    eventSource: null,
    pollTimer: null,
    elapsedTimer: null,
    liveStreamTimer: null,
    bgRunsTimer: null,
    fileSearchTimer: null,
    streamText: '',
    streamThoughts: '',
    toolEvents: [],
    toolEventsExpanded: false,
    queuedCount: 0,
    pendingAttachments: [],
    auxDrawerOpen: false,
    auxLoading: false,
    auxContextData: null,
    pinnedFiles: new Set(),
    excludedFiles: new Set(),
    acOpen: false,
    acMode: '',
    acItems: [],
    acSelectedIdx: 0,
    acAnchorStart: 0,
    projectFilesCache: new Map(),
    disposed: false,
    detailSeq: 0,
    isSyncingModels: false,
    isRefreshingDashboard: false,
    optimisticHumanText: '',
    draftText: '',
    autoDraftConvId: null,
  };

  function formatElapsed(ms) {
    const sec = Math.max(0, Math.floor((Number(ms) || 0) / 1000));
    if (sec < 60) return `${sec}s`;
    if (sec < 3600) {
      const m = Math.floor(sec / 60);
      const s = sec % 60;
      return `${m}m ${String(s).padStart(2, '0')}s`;
    }
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = sec % 60;
    return `${h}h ${String(m).padStart(2, '0')}m ${String(s).padStart(2, '0')}s`;
  }

  function initSeenStore(convs) {
    let dirty = false;
    if (!_SEEN_STORE.baselineAt) {
      _SEEN_STORE.baselineAt = new Date().toISOString();
      dirty = true;
      for (const c of convs || []) {
        if (c && c.id && c.last_completed_at) {
          _SEEN_STORE.seenByConv[c.id] = _maxIso(_SEEN_STORE.seenByConv[c.id], c.last_completed_at);
        }
      }
    }
    if (state.activeConvId) {
      const activeC = (convs || []).find((c) => c && c.id === state.activeConvId);
      const nextTs = _maxIso(activeC?.last_completed_at || '', new Date().toISOString());
      if (_SEEN_STORE.seenByConv[state.activeConvId] !== nextTs) {
        _SEEN_STORE.seenByConv[state.activeConvId] = nextTs;
        dirty = true;
      }
    }
    if (dirty) _saveSeenStore(_SEEN_STORE);
  }
  initSeenStore(state.conversations);

  function markConvSeen(convId, completedAt = '') {
    if (!convId) return;
    state.unreadCompletedConvs.delete(convId);
    const matched = state.conversations.find((c) => c && c.id === convId);
    const bestTs = _maxIso(
      _maxIso(_SEEN_STORE.seenByConv[convId], completedAt || matched?.last_completed_at || ''),
      new Date().toISOString(),
    );
    _SEEN_STORE.seenByConv[convId] = bestTs;
    _saveSeenStore(_SEEN_STORE);
  }

  function isConvUnreadCompleted(conv) {
    if (!conv || !conv.id) return false;
    const cid = conv.id;
    const isRunning = state.runningJobsByConv.has(cid) || (cid === state.activeConvId && Boolean(state.activeJob));
    if (isRunning) return false;
    if (cid === state.activeConvId) return false;
    if (state.unreadCompletedConvs.has(cid)) return true;
    const doneAt = String(conv.last_completed_at || '');
    if (!doneAt) return false;
    const seenAt = _SEEN_STORE.seenByConv[cid] || _SEEN_STORE.baselineAt || '';
    return Boolean(seenAt && doneAt > seenAt);
  }

  function isContainerMounted() {
    if (state.disposed || isStaleMount()) return false;
    const section = container.closest('.section');
    if (section && !section.classList.contains('active')) return false;
    return true;
  }

  function isContainerVisible() {
    return isContainerMounted() && !document.hidden;
  }

  function stopJobPolling() {
    if (state.eventSource) {
      try { state.eventSource.close(); } catch (_) {}
      state.eventSource = null;
    }
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
    if (state.elapsedTimer) {
      clearInterval(state.elapsedTimer);
      state.elapsedTimer = null;
    }
    if (state.liveStreamTimer) {
      clearTimeout(state.liveStreamTimer);
      state.liveStreamTimer = null;
    }
  }

  function patchSidebarRunningDots() {
    const groupsEl = container.querySelector('#ag-sb-groups');
    if (!groupsEl) return;
    groupsEl.querySelectorAll('.ag-thread-row').forEach((row) => {
      const btn = row.querySelector('[data-conv-id]');
      const cid = btn?.dataset?.convId;
      if (!cid) return;
      const runMeta = state.runningJobsByConv.get(cid)
        || (cid === state.activeConvId && state.activeJob ? state.activeJob : null);
      const isRun = Boolean(runMeta);
      row.classList.toggle('is-running', isRun);
      let dot = btn.querySelector('.ag-thread-running-dot');
      if (isRun) {
        const tip = `Đang chạy ngầm: ${runMeta.stage || 'Đang xử lý...'}`;
        if (!dot) {
          dot = document.createElement('span');
          dot.className = 'ag-thread-running-dot';
          dot.setAttribute('aria-label', 'Running in background');
          btn.insertBefore(dot, btn.firstChild);
        }
        dot.title = tip;
      } else if (dot) {
        dot.remove();
      }
    });
  }

  let bgRunsInFlight = false;
  async function syncBackgroundRunningJobs() {
    if (!isContainerMounted() || bgRunsInFlight) return;
    bgRunsInFlight = true;
    try {
      const { status, data } = await apiJson('/api/runs/active');
      if (!isContainerMounted() || status !== 200 || !data?.ok) return;
      const prevIds = new Set(state.runningJobsByConv.keys());
      const nextMap = new Map();
      const runs = Array.isArray(data.active_runs) ? data.active_runs : [];
      for (const r of runs) {
        if (r && r.source === 'chat_job' && r.conversation_id) {
          nextMap.set(String(r.conversation_id), {
            job_id: r.id,
            status: r.execution_status || 'running',
            mode: r.kind === 'planning' ? 'planning' : (r.kind === 'goal' ? 'goal' : 'standard'),
            stage: r.stage || '',
          });
        }
      }
      state.runningJobsByConv = nextMap;
      patchSidebarRunningDots();
      const finishedBgIds = [];
      for (const oldId of prevIds) {
        if (!nextMap.has(oldId) && oldId !== state.activeConvId) {
          finishedBgIds.push(oldId);
        }
      }
      if (finishedBgIds.length) {
        await refreshConversationsList();
        for (const fid of finishedBgIds) {
          const conv = state.conversations.find((c) => c && c.id === fid);
          const doneAt = String(conv?.last_completed_at || '');
          const seenAt = _SEEN_STORE.seenByConv[fid] || _SEEN_STORE.baselineAt || '';
          if (doneAt && (!seenAt || doneAt > seenAt)) {
            state.unreadCompletedConvs.add(fid);
          }
        }
        if (isContainerMounted()) {
          const groupsEl = container.querySelector('#ag-sb-groups');
          if (groupsEl) {
            groupsEl.innerHTML = buildSidebarGroupsHtml();
            bindSidebarGroupsEvents(groupsEl);
          }
          if (workspaceDock && (!state.activeConvId || state.dockViewAll)) {
            render();
          }
        }
      }
    } catch (_) {
      // Transient hiccup: ignore silently
    } finally {
      bgRunsInFlight = false;
    }
  }

  let visResyncInFlight = false;
  async function handleVisibilityOrOnlineReturn() {
    if (document.hidden || !isContainerMounted() || visResyncInFlight) return;
    visResyncInFlight = true;
    try {
      const convId = state.activeConvId;
      const job = state.activeJob;
      if (convId && job && job.job_id) {
        const { status, data } = await apiJson(
          `/api/conversations/${encodeURIComponent(convId)}/jobs/${encodeURIComponent(job.job_id)}`
        ).catch(() => ({ status: 0, data: null }));
        if (!isContainerMounted() || state.activeConvId !== convId || state.activeJob?.job_id !== job.job_id) return;
        if (status === 200 && data?.ok && data.job) {
          state.activeJob = data.job;
          state.streamText = String(data.job.stream_text || '');
          state.streamThoughts = String(data.job.stream_thoughts || '');
          state.toolEvents = Array.isArray(data.job.tool_events) ? data.job.tool_events : [];
          state.queuedCount = Number(data.job.queued_count || 0);
          state.isCancelling = data.job.status === 'cancelling';
          const st = data.job.status;
          if (st === 'completed' || st === 'failed' || st === 'cancelled' || st === 'interrupted') {
            await finalizeJobView(convId, data.job);
          } else {
            patchThinkingBanner();
            if (!state.eventSource || state.eventSource.readyState === EventSource.CLOSED) {
              connectJobStream(convId, data.job.job_id);
            }
          }
        } else if (status === 404) {
          await loadDetail(convId);
          if (isContainerMounted() && state.activeConvId === convId) render();
        }
      } else if (convId) {
        await syncBackgroundRunningJobs();
        if (isContainerMounted() && state.activeConvId === convId && state.runningJobsByConv.has(convId)) {
          await loadDetail(convId);
          if (isContainerMounted() && state.activeConvId === convId) render();
        }
        return;
      }
      await syncBackgroundRunningJobs();
    } finally {
      visResyncInFlight = false;
    }
  }

  const onVisibilityChange = () => {
    if (document.visibilityState === 'visible') {
      handleVisibilityOrOnlineReturn();
    }
  };
  const onBrowserOnline = () => {
    handleVisibilityOrOnlineReturn();
  };
  document.addEventListener('visibilitychange', onVisibilityChange);
  window.addEventListener('online', onBrowserOnline);

  state.bgRunsTimer = setInterval(() => {
    if (!isContainerMounted()) {
      clearInterval(state.bgRunsTimer);
      state.bgRunsTimer = null;
      return;
    }
    if (document.hidden) return;
    if (state.runningJobsByConv.size > 0 || state.isSending) {
      syncBackgroundRunningJobs();
    }
  }, 5000);

  innerCleanup = () => {
    state.disposed = true;
    document.removeEventListener('visibilitychange', onVisibilityChange);
    window.removeEventListener('online', onBrowserOnline);
    stopJobPolling();
    if (state.bgRunsTimer) {
      clearInterval(state.bgRunsTimer);
      state.bgRunsTimer = null;
    }
    if (state.fileSearchTimer) {
      clearTimeout(state.fileSearchTimer);
      state.fileSearchTimer = null;
    }
  };
  if (isStaleMount()) {
    innerCleanup();
    return;
  }

  function formatCompactToolLine(lblRaw, detRaw) {
    const clean = (v) => String(v || '').replace(/\s+/g, ' ').trim();
    let lbl = clean(lblRaw);
    let det = clean(detRaw);

    // Strip verbose shell wrapper noise like `/bin/zsh -lc '...'` for cleaner 1-line pills
    const unwrapShell = (s) => s
      .replace(/^Vừa chạy xong:\s*/i, '')
      .replace(/^Đang chạy:\s*/i, '')
      .replace(/^\/bin\/(?:zsh|bash|sh)\s+-[a-z]+\s+/i, '')
      .replace(/^['"]|['"]$/g, '')
      .trim();

    const shortLbl = unwrapShell(lbl);
    const shortDet = unwrapShell(det);

    // Deduplicate when label already includes detail (e.g. Codex command execution events)
    if (shortDet && (shortLbl.includes(shortDet.slice(0, 24)) || shortDet.includes(shortLbl.slice(0, 24)))) {
      const best = shortDet.length >= shortLbl.length ? shortDet : shortLbl;
      return { primary: best, secondary: '' };
    }
    if (!shortDet) {
      return { primary: shortLbl || lbl || 'tool', secondary: '' };
    }
    return { primary: shortLbl || lbl || 'tool', secondary: shortDet };
  }

  const MAX_RECENT_TOOL_EVENTS = 3;

  function renderToolEventsHtml(list) {
    if (!Array.isArray(list) || !list.length) return '';
    const hiddenCount = Math.max(0, list.length - MAX_RECENT_TOOL_EVENTS);
    const showAll = Boolean(state.toolEventsExpanded && hiddenCount > 0);
    const visible = showAll ? list : list.slice(-MAX_RECENT_TOOL_EVENTS);
    const toggleHtml = hiddenCount > 0
      ? `<button type="button" class="ag-tool-toggle" data-toggle-tools="1" aria-expanded="${showAll ? 'true' : 'false'}" title="${showAll ? `Thu gọn về ${MAX_RECENT_TOOL_EVENTS} bước mới nhất` : `Bấm để xem thêm ${hiddenCount} bước trước đã ẩn`}">${showAll ? `▾ Thu gọn (chỉ hiện ${MAX_RECENT_TOOL_EVENTS} mới nhất)` : `▸ Đã ẩn ${hiddenCount} bước trước`}</button>`
      : '';
    const chipsHtml = visible.map((t) => {
      const st = t.state || 'running';
      const isDone = st === 'completed' || st === 'done';
      const cls = isDone ? 'is-done' : (st === 'error' ? 'is-error' : 'is-running');
      const icon = isDone ? '✓' : (st === 'error' ? '✕' : '●');
      const rawLbl = t.label || t.name || 'tool';
      const rawDet = t.detail || '';
      const fullTitle = rawDet && !String(rawLbl).includes(String(rawDet).slice(0, 24))
        ? `${rawLbl}: ${rawDet}`
        : rawLbl;
      const { primary, secondary } = formatCompactToolLine(rawLbl, rawDet);
      const secHtml = secondary ? `<span class="ag-tool-detail">${esc(secondary)}</span>` : '';
      return `<span class="ag-tool-chip ${cls}" title="${esc(fullTitle)}"><span class="ag-tool-ic">${icon}</span><span class="ag-tool-label">${esc(primary)}</span>${secHtml}</span>`;
    }).join('');
    return `${toggleHtml}${chipsHtml}`;
  }

  function renderPersistedToolTrailHtml(steps) {
    if (!Array.isArray(steps) || !steps.length) return '';
    let readCount = 0;
    let searchCount = 0;
    let editCount = 0;
    let cmdCount = 0;
    for (const s of steps) {
      const n = String(s?.name || '').toLowerCase();
      if (n === 'read_file' || n === 'view_file' || n === 'list_dir' || n === 'workspace_stats') readCount += 1;
      else if (n === 'grep_search' || n === 'find_files' || n === 'find_by_name') searchCount += 1;
      else if (n === 'edit_file' || n === 'write_file' || n === 'file_change') editCount += 1;
      else if (n === 'run_command' || n === 'command_execution') cmdCount += 1;
    }
    const summaryParts = [];
    if (readCount) summaryParts.push(`đọc ${readCount}`);
    if (searchCount) summaryParts.push(`tìm ${searchCount}`);
    if (editCount) summaryParts.push(`sửa ${editCount}`);
    if (cmdCount) summaryParts.push(`lệnh ${cmdCount}`);
    const breakdown = summaryParts.length ? ` · ${summaryParts.join(' · ')}` : '';
    const chipsHtml = steps.map((t) => {
      const st = t?.state || 'done';
      const isDone = st === 'completed' || st === 'done';
      const cls = isDone ? 'is-done' : (st === 'error' ? 'is-error' : 'is-running');
      const icon = isDone ? '✓' : (st === 'error' ? '✕' : '●');
      const rawLbl = t?.label || t?.name || 'tool';
      const rawDet = t?.detail || '';
      const fullTitle = rawDet && !String(rawLbl).includes(String(rawDet).slice(0, 24))
        ? `${rawLbl}: ${rawDet}`
        : rawLbl;
      const { primary, secondary } = formatCompactToolLine(rawLbl, rawDet);
      const secHtml = secondary ? `<span class="ag-tool-detail">${esc(secondary)}</span>` : '';
      const n = String(t?.name || '').toLowerCase();
      const canOpenFile = (n === 'read_file' || n === 'view_file' || n === 'edit_file' || n === 'write_file') && rawDet && !rawDet.includes(' ');
      if (canOpenFile) {
        return `<button type="button" class="ag-tool-chip is-clickable ${cls}" data-open-file="${esc(rawDet)}" title="${esc(fullTitle)} (bấm để mở tệp)"><span class="ag-tool-ic">${icon}</span><span class="ag-tool-label">${esc(primary)}</span>${secHtml}</button>`;
      }
      return `<span class="ag-tool-chip ${cls}" title="${esc(fullTitle)}"><span class="ag-tool-ic">${icon}</span><span class="ag-tool-label">${esc(primary)}</span>${secHtml}</span>`;
    }).join('');
    return `
      <details class="ag-msg-tool-trail">
        <summary>Đã thực hiện ${steps.length} bước${esc(breakdown)}</summary>
        <div class="ag-msg-tool-trail-body">${chipsHtml}</div>
      </details>
    `;
  }

  function planningThinkingTitleHtml(job, liveAgents) {
    const phase = String(job?.planning_phase || '').toLowerCase();
    const rnd = Number(job?.planning_round || 0);
    if (phase === 'execution') {
      return `⚡ <strong>Đang triển khai</strong>${rnd ? ` · Vòng ${rnd}` : ''}`;
    }
    if (phase === 'exec_review') {
      return `🔍 <strong>Đang phản biện kiểm tra</strong>${rnd ? ` · Vòng ${rnd}` : ''}`;
    }
    if (phase === 'exec_report') {
      return '<strong>Đang tổng hợp báo cáo nghiệm thu</strong>';
    }
    if (phase === 'synthesis') {
      return '<strong>Đang chốt kế hoạch cuối cùng</strong>';
    }
    if (phase === 'clarification') {
      return '<strong>Đang tổng hợp câu hỏi làm rõ</strong>';
    }
    const cnt = liveAgents.length || Number((state.planningConfig?.participants || []).length) || 3;
    return `<strong>Đang lập kế hoạch</strong> (${cnt} model${rnd ? ` · Vòng ${rnd}` : ''})`;
  }

  function renderPlanningLiveChipsHtml(list) {
    if (!Array.isArray(list) || !list.length) return '';
    return list.map((p) => {
      const st = p.status || 'queued';
      const vd = p.verdict || '';
      const cls = st === 'running'
        ? 'is-running'
        : st === 'error'
          ? 'is-error'
          : (vd === 'AGREE' || vd === 'PASS' || st === 'done')
            ? (vd === 'NEED_USER_INPUT' ? 'is-clarify' : (vd === 'REVISE' || vd === 'NEEDS_FIX') ? 'is-revise' : 'is-done')
            : '';
      const dur = p.duration_ms > 0 && (st === 'done' || st === 'error') ? ` · ${formatElapsed(p.duration_ms)}` : '';
      const modelTxt = p.model ? ` (${p.model})` : '';
      const statusTxt = st === 'running'
        ? (p.stage || 'Đang xử lý...')
        : st === 'error'
          ? 'Lỗi'
          : st === 'cancelled'
            ? 'Đã dừng'
            : vd === 'PASS'
              ? 'PASS'
              : vd === 'NEEDS_FIX'
                ? 'Yêu cầu sửa'
                : vd === 'AGREE'
                  ? 'Đồng thuận'
                  : vd === 'NEED_USER_INPUT'
                    ? 'Cần hỏi bạn'
                    : vd === 'REVISE' || vd === 'PROPOSAL'
                      ? 'Đã góp ý'
                      : st === 'done'
                        ? (p.stage || 'Xong')
                        : (p.stage || 'Chờ lượt');
      const execMark = (p.is_executor || p.role === 'executor') ? '<span title="Execution Agent" style="color:var(--green)">⚡</span>' : '';
      return `
        <span class="ag-plan-live-chip ${cls}" title="${esc(`${p.name}${modelTxt}: ${p.stage || statusTxt}`)}">
          <span class="ag-live-dot"></span>
          ${execMark}<strong>${esc(p.name)}</strong>
          ${p.model ? `<span class="mono" style="font-size:10px;opacity:.85">${esc(p.model)}</span>` : ''}
          <span>· ${esc(statusTxt)}${esc(dur)}</span>
        </span>
      `;
    }).join('');
  }

  function patchThinkingBanner() {
    const box = container.querySelector('#ag-thinking-box');
    if (!box || !state.activeJob) return;
    const scrollEl = container.querySelector('#ag-messages-scroll');
    const nearBottom = !scrollEl || (scrollEl.scrollHeight - scrollEl.scrollTop - scrollEl.clientHeight < 140);

    const elapsedEl = box.querySelector('#ag-thinking-elapsed');
    const stageEl = box.querySelector('#ag-thinking-stage');
    const liveAgentsEl = box.querySelector('#ag-plan-live-agents');
    const toolsEl = box.querySelector('#ag-live-tools');
    const thoughtWrap = box.querySelector('#ag-live-thought');
    const thoughtBody = box.querySelector('#ag-live-thought-body');
    const queuedEl = box.querySelector('#ag-queued-pill');
    const streamWrap = box.querySelector('#ag-live-stream-wrap');
    const streamMd = box.querySelector('#ag-live-stream-md');

    if (elapsedEl) {
      const stepsTxt = state.activeJob.steps > 0 ? ` · ${state.activeJob.steps} bước` : '';
      elapsedEl.textContent = `${formatElapsed(state.activeJob.elapsed_ms)}${stepsTxt}`;
    }
    if (stageEl) {
      stageEl.textContent = state.activeJob.stage || 'Đang xử lý...';
    }
    if (queuedEl) {
      const qn = Number(state.queuedCount || state.activeJob.queued_count || 0);
      queuedEl.style.display = qn > 0 ? '' : 'none';
      queuedEl.textContent = `⏳ Đã xếp hàng: ${qn}`;
    }
    if (liveAgentsEl && state.activeJob.mode === 'planning') {
      const liveList = state.activeJob.participants_status || [];
      liveAgentsEl.innerHTML = renderPlanningLiveChipsHtml(liveList);
      const planTitleEl = box.querySelector('#ag-plan-thinking-title');
      if (planTitleEl) {
        planTitleEl.innerHTML = planningThinkingTitleHtml(state.activeJob, liveList);
      }
    }
    if (state.activeJob.mode === 'goal') {
      const goalIter = Number(state.activeJob.goal_iteration || 1);
      const goalMax = Number(state.activeJob.goal_max_iterations || state.goalConfig.maxIterations || 5);
      const goalTitleEl = box.querySelector('#ag-goal-thinking-title');
      if (goalTitleEl) {
        goalTitleEl.innerHTML = `<strong>Đang chạy Goal</strong> · Vòng ${goalIter}/${goalMax}`;
      }
      const goalBarIter = container.querySelector('#ag-goal-live-iter');
      if (goalBarIter) goalBarIter.textContent = `Vòng ${goalIter}/${goalMax}`;
      const goalBarStage = container.querySelector('#ag-goal-live-stage');
      if (goalBarStage) goalBarStage.textContent = state.activeJob.stage || 'Đang thực thi & kiểm chứng...';
    }
    if (toolsEl) {
      const nextToolsHtml = renderToolEventsHtml(state.toolEvents);
      if (toolsEl._lastHtml !== nextToolsHtml) {
        toolsEl.innerHTML = nextToolsHtml;
        toolsEl._lastHtml = nextToolsHtml;
      }
      toolsEl.classList.toggle('is-expanded', Boolean(state.toolEventsExpanded && state.toolEvents.length > MAX_RECENT_TOOL_EVENTS));
      toolsEl.style.display = state.toolEvents.length ? '' : 'none';
    }
    if (thoughtWrap && thoughtBody) {
      if (state.streamThoughts) {
        thoughtWrap.style.display = '';
        thoughtBody.textContent = state.streamThoughts;
        thoughtBody.scrollTop = thoughtBody.scrollHeight;
      } else {
        thoughtWrap.style.display = 'none';
      }
    }
    if (streamWrap && streamMd) {
      if (state.streamText) {
        streamWrap.style.display = '';
        const liveHtml = renderMarkdown(state.streamText, { isStreaming: true });
        streamMd.innerHTML = `${liveHtml}<span class="ag-stream-cursor" aria-hidden="true"></span>`;
        if (!workspaceDock && hasWideVisualHtml(liveHtml)) {
          box.classList.add('has-viz-wide');
          container.querySelector('.ag-messages-inner')?.classList.add('has-viz-stream');
        }
      } else {
        streamWrap.style.display = 'none';
      }
    }
    const liveDetailsEl = box.querySelector('#ag-live-details');
    const liveDetailsSum = box.querySelector('#ag-live-details-summary');
    if (liveDetailsEl && liveDetailsSum) {
      const isPlan = state.activeJob.mode === 'planning';
      const stepCnt = state.toolEvents.length || Number(state.activeJob.steps || 0);
      const hasAny = isPlan
        ? Boolean((state.activeJob.participants_status || []).length || stepCnt || state.activeJob.stage)
        : Boolean(stepCnt || state.streamThoughts);
      liveDetailsEl.style.display = hasAny ? '' : 'none';
      if (isPlan) {
        const list = state.activeJob.participants_status || [];
        const running = list.filter((p) => p.status === 'running').map((p) => p.name);
        liveDetailsSum.textContent = running.length
          ? `Chi tiết tiến trình · ${running.join(', ')}${stepCnt ? ` · ${stepCnt} bước` : ''}`
          : `Chi tiết tiến trình${stepCnt ? ` · ${stepCnt} bước` : ''}`;
      } else {
        liveDetailsSum.textContent = stepCnt
          ? `Xem ${stepCnt} bước xử lý${state.streamThoughts ? ' & suy luận' : ''}`
          : 'Xem suy luận trực tiếp';
      }
    }
    if (nearBottom && scrollEl) {
      scrollEl.scrollTop = scrollEl.scrollHeight;
    }
  }

  function scheduleLiveStreamPatch() {
    if (state.liveStreamTimer) return;
    state.liveStreamTimer = setTimeout(() => {
      state.liveStreamTimer = null;
      patchThinkingBanner();
    }, 80);
  }

  async function finalizeJobView(convId, jobObj) {
    if (state.disposed || isStaleMount() || state.activeConvId !== convId) return;
    stopJobPolling();
    state.isSending = false;
    state.isCancelling = false;
    state.activeJob = null;
    state.optimisticHumanText = '';
    state.streamText = '';
    state.streamThoughts = '';
    state.toolEvents = [];
    state.toolEventsExpanded = false;
    state.liveDetailsOpen = false;
    state.queuedCount = 0;
    state.runningJobsByConv.delete(convId);
    const st = jobObj?.status;
    if (st === 'completed') {
      if (isContainerVisible() && state.activeConvId === convId) {
        markConvSeen(convId, jobObj.finished_at_iso || jobObj.finished_at || new Date().toISOString());
      } else {
        state.unreadCompletedConvs.add(convId);
      }
    }
    if (jobObj?.mode === 'goal' && st === 'completed') {
      state.workflowMode = '';
      state.goalConfig.successCriteria = '';
    }
    if (st === 'failed' && typeof window.toast === 'function') {
      window.toast(`❌ ${jobObj.error || 'Xử lý thất bại'}`, 'var(--red)');
    } else if (st === 'cancelled' && typeof window.toast === 'function') {
      window.toast('⏹️ Đã dừng phản hồi CLI');
    } else if (st === 'interrupted' && typeof window.toast === 'function') {
      window.toast(`⚡ ${jobObj.interrupted_reason || 'Phiên xử lý bị gián đoạn'}`, 'var(--yellow)');
    }
    await Promise.all([refreshConversationsList(), loadDetail(convId)]);
    if (!state.disposed && !isStaleMount() && state.activeConvId === convId) {
      render();
      container.querySelector('#ag-textarea')?.focus();
    }
  }

  function startJobPolling(convId, jobId) {
    stopJobPolling();
    let inFlight = false;
    let lastMessagesPosted = Number(state.activeJob?.messages_posted || 0);
    const timer = state.pollTimer = setInterval(async () => {
      if (state.pollTimer !== timer) return;
      if (!isContainerMounted() || state.activeConvId !== convId) {
        stopJobPolling();
        return;
      }
      if (document.hidden || inFlight) return;
      inFlight = true;
      try {
        const { status, data } = await apiJson(
          `/api/conversations/${encodeURIComponent(convId)}/jobs/${encodeURIComponent(jobId)}`
        );
        if (state.pollTimer !== timer || state.disposed || isStaleMount()
            || state.activeConvId !== convId || state.activeJob?.job_id !== jobId) return;
        if (status === 404) {
          await finalizeJobView(convId, null);
          return;
        }
        if (status >= 500 || status === 0) {
          // Transient gateway/proxy/network error during long runs or server restarts: keep polling silently
          return;
        }
        if (!data?.ok || !data.job) {
          await finalizeJobView(convId, null);
          return;
        }
        state.activeJob = data.job;
        state.streamText = String(data.job.stream_text || '');
        state.streamThoughts = String(data.job.stream_thoughts || '');
        state.toolEvents = Array.isArray(data.job.tool_events) ? data.job.tool_events : [];
        state.queuedCount = Number(data.job.queued_count || 0);
        const st = data.job.status;
        if (st === 'completed' || st === 'failed' || st === 'cancelled' || st === 'interrupted') {
          await finalizeJobView(convId, data.job);
        } else {
          const posted = Number(data.job.messages_posted || 0);
          if ((data.job.mode === 'planning' || data.job.mode === 'goal') && posted > lastMessagesPosted) {
            lastMessagesPosted = posted;
            const scrollEl = container.querySelector('#ag-messages-scroll');
            const nearBottom = !scrollEl || (scrollEl.scrollHeight - scrollEl.scrollTop - scrollEl.clientHeight < 140);
            const prevScrollTop = scrollEl ? scrollEl.scrollTop : 0;
            state.optimisticHumanText = '';
            await loadDetail(convId, { keepPolling: true });
            if (!state.disposed && !isStaleMount() && state.activeConvId === convId) {
              render({ preserveScroll: !nearBottom, scrollTop: prevScrollTop });
            }
          } else {
            patchThinkingBanner();
          }
        }
      } catch (_) {
        // Transient network hiccup: keep polling silently
      } finally {
        inFlight = false;
      }
    }, 1000);
  }

  function connectJobStream(convId, jobId) {
    stopJobPolling();
    if (typeof window.EventSource !== 'function') {
      startJobPolling(convId, jobId);
      return;
    }
    const url = `/api/conversations/${encodeURIComponent(convId)}/jobs/${encodeURIComponent(jobId)}/stream`;
    let es;
    try {
      es = new EventSource(url, { withCredentials: true });
    } catch (_) {
      startJobPolling(convId, jobId);
      return;
    }
    state.eventSource = es;
    let openedOnce = false;
    let errCount = 0;
    let lastMessagesPosted = Number(state.activeJob?.messages_posted || 0);
    const localStartWall = Date.now() - Number(state.activeJob?.elapsed_ms || 0);

    state.elapsedTimer = setInterval(() => {
      if (!isContainerMounted()) {
        stopJobPolling();
        return;
      }
      if (document.hidden) return;
      if (state.activeJob) {
        state.activeJob.elapsed_ms = Math.max(Number(state.activeJob.elapsed_ms || 0), Date.now() - localStartWall);
        const el = container.querySelector('#ag-thinking-elapsed');
        if (el) {
          const stepsTxt = state.activeJob.steps > 0 ? ` · ${state.activeJob.steps} bước` : '';
          el.textContent = `${formatElapsed(state.activeJob.elapsed_ms)}${stepsTxt}`;
        }
      }
    }, 1000);

    const parseData = (ev) => {
      try { return JSON.parse(ev.data || '{}'); } catch (_) { return {}; }
    };

    es.onopen = () => {
      openedOnce = true;
      errCount = 0;
    };

    es.addEventListener('snapshot', (ev) => {
      if (state.eventSource !== es) return;
      const snap = parseData(ev);
      if (snap.job_id) {
        state.activeJob = snap;
        state.streamText = String(snap.stream_text || '');
        state.streamThoughts = String(snap.stream_thoughts || '');
        state.toolEvents = Array.isArray(snap.tool_events) ? snap.tool_events : [];
        state.queuedCount = Number(snap.queued_count || 0);
        lastMessagesPosted = Number(snap.messages_posted || lastMessagesPosted);
        patchThinkingBanner();
      }
    });

    es.addEventListener('stage', (ev) => {
      if (state.eventSource !== es || !state.activeJob) return;
      const d = parseData(ev);
      if (d.stage) state.activeJob.stage = d.stage;
      if (d.steps != null) state.activeJob.steps = d.steps;
      patchThinkingBanner();
    });

    es.addEventListener('thought', (ev) => {
      if (state.eventSource !== es) return;
      const d = parseData(ev);
      if (d.delta) {
        state.streamThoughts = (state.streamThoughts + d.delta).slice(-16000);
      }
      if (d.stage && state.activeJob) state.activeJob.stage = d.stage;
      scheduleLiveStreamPatch();
    });

    es.addEventListener('tool', (ev) => {
      if (state.eventSource !== es) return;
      const d = parseData(ev);
      if (d.tool && typeof d.tool === 'object') {
        const tid = String(d.tool.id || '');
        let replaced = false;
        if (tid) {
          for (let i = state.toolEvents.length - 1; i >= 0; i -= 1) {
            if (state.toolEvents[i].id === tid) {
              state.toolEvents[i] = { ...state.toolEvents[i], ...d.tool };
              replaced = true;
              break;
            }
          }
        }
        if (!replaced) {
          state.toolEvents.push(d.tool);
          if (state.toolEvents.length > 50) state.toolEvents = state.toolEvents.slice(-50);
        }
      }
      if (d.stage && state.activeJob) state.activeJob.stage = d.stage;
      if (d.steps != null && state.activeJob) state.activeJob.steps = d.steps;
      scheduleLiveStreamPatch();
    });

    es.addEventListener('delta', (ev) => {
      if (state.eventSource !== es) return;
      const d = parseData(ev);
      if (typeof d.delta === 'string' && d.delta) {
        if (d.reset) state.streamText = d.delta;
        else state.streamText = (state.streamText + d.delta).slice(-120000);
      }
      if (d.stage && state.activeJob) state.activeJob.stage = d.stage;
      scheduleLiveStreamPatch();
    });

    es.addEventListener('queued', (ev) => {
      if (state.eventSource !== es) return;
      const d = parseData(ev);
      state.queuedCount = Number(d.queued_count ?? d.queued_followups ?? state.queuedCount);
      if (state.activeJob) state.activeJob.queued_count = state.queuedCount;
      patchThinkingBanner();
    });

    es.addEventListener('planning', async (ev) => {
      if (state.eventSource !== es || state.disposed || state.activeConvId !== convId || !state.activeJob) return;
      const d = parseData(ev);
      if (d.phase) state.activeJob.planning_phase = d.phase;
      if (d.stage) state.activeJob.stage = d.stage;
      if (d.steps != null) state.activeJob.steps = d.steps;
      if (Array.isArray(d.participants_status)) state.activeJob.participants_status = d.participants_status;
      if (d.reset_tools) {
        state.toolEvents = [];
      }
      if (d.tool_event && typeof d.tool_event === 'object') {
        const tid = String(d.tool_event.id || '');
        let replaced = false;
        if (tid) {
          for (let i = state.toolEvents.length - 1; i >= 0; i -= 1) {
            if (state.toolEvents[i].id === tid) {
              state.toolEvents[i] = { ...state.toolEvents[i], ...d.tool_event };
              replaced = true;
              break;
            }
          }
        }
        if (!replaced) {
          state.toolEvents.push(d.tool_event);
          if (state.toolEvents.length > 50) state.toolEvents = state.toolEvents.slice(-50);
        }
      }
      const posted = Number(d.messages_posted ?? lastMessagesPosted);
      state.activeJob.messages_posted = posted;
      if (posted > lastMessagesPosted) {
        lastMessagesPosted = posted;
        const scrollEl = container.querySelector('#ag-messages-scroll');
        const nearBottom = !scrollEl || (scrollEl.scrollHeight - scrollEl.scrollTop - scrollEl.clientHeight < 140);
        const prevScrollTop = scrollEl ? scrollEl.scrollTop : 0;
        state.optimisticHumanText = '';
        await loadDetail(convId, { keepPolling: true });
        if (!state.disposed && !isStaleMount() && state.activeConvId === convId) {
          render({ preserveScroll: !nearBottom, scrollTop: prevScrollTop });
        }
      } else {
        patchThinkingBanner();
      }
    });

    es.addEventListener('goal', async (ev) => {
      if (state.eventSource !== es || state.disposed || state.activeConvId !== convId || !state.activeJob) return;
      const d = parseData(ev);
      if (d.iteration != null) state.activeJob.goal_iteration = Number(d.iteration);
      if (d.max_iterations != null) state.activeJob.goal_max_iterations = Number(d.max_iterations);
      if (d.goal_status) state.activeJob.goal_status = d.goal_status;
      if (d.goal_text) state.activeJob.goal_text = d.goal_text;
      if (d.stage) state.activeJob.stage = d.stage;
      if (d.steps != null) state.activeJob.steps = d.steps;
      if (d.reset_stream) {
        state.streamText = '';
        state.streamThoughts = '';
        state.toolEvents = [];
        state.toolEventsExpanded = false;
      }
      const posted = Number(d.messages_posted ?? lastMessagesPosted);
      state.activeJob.messages_posted = posted;
      if (posted > lastMessagesPosted) {
        lastMessagesPosted = posted;
        const scrollEl = container.querySelector('#ag-messages-scroll');
        const nearBottom = !scrollEl || (scrollEl.scrollHeight - scrollEl.scrollTop - scrollEl.clientHeight < 140);
        const prevScrollTop = scrollEl ? scrollEl.scrollTop : 0;
        state.optimisticHumanText = '';
        await loadDetail(convId, { keepPolling: true });
        if (!state.disposed && !isStaleMount() && state.activeConvId === convId) {
          render({ preserveScroll: !nearBottom, scrollTop: prevScrollTop });
        }
      } else {
        patchThinkingBanner();
      }
    });

    es.addEventListener('turn_complete', async (ev) => {
      if (state.eventSource !== es || state.disposed || state.activeConvId !== convId) return;
      const d = parseData(ev);
      state.streamText = '';
      state.streamThoughts = '';
      state.toolEvents = [];
      state.toolEventsExpanded = false;
      state.optimisticHumanText = '';
      state.queuedCount = Number(d.queued_remaining ?? 0);
      if (state.activeJob) {
        state.activeJob.stage = d.stage || 'Đang xử lý tin nhắn tiếp theo trong hàng đợi...';
        state.activeJob.queued_count = state.queuedCount;
      }
      await loadDetail(convId, { keepPolling: true });
      if (!state.disposed && !isStaleMount() && state.activeConvId === convId) render();
    });

    es.addEventListener('done', async (ev) => {
      if (state.eventSource !== es || state.disposed || state.activeConvId !== convId) return;
      const snap = parseData(ev);
      await finalizeJobView(convId, snap);
    });

    es.onerror = () => {
      if (state.eventSource !== es) return;
      errCount += 1;
      if (!openedOnce || errCount >= 3 || es.readyState === EventSource.CLOSED) {
        startJobPolling(convId, jobId);
      }
    };
  }

  async function cancelActiveJob() {
    const job = state.activeJob;
    if (!job || !state.activeConvId || state.isCancelling) return;
    state.isCancelling = true;
    render();
    try {
      const { data } = await apiJson(
        `/api/conversations/${encodeURIComponent(state.activeConvId)}/jobs/${encodeURIComponent(job.job_id)}/cancel`,
        { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' }
      );
      if (state.activeJob?.job_id !== job.job_id) return;
      if (!data?.ok || !data.job) throw new Error(data?.error || 'Máy chủ chưa xác nhận yêu cầu dừng');
      state.activeJob = data.job;
      patchThinkingBanner();
      if (typeof window.toast === 'function') window.toast('⏹️ Đang dừng tiến trình CLI...');
    } catch (err) {
      if (state.activeJob?.job_id !== job.job_id) return;
      state.isCancelling = false;
      if (typeof window.toast === 'function') window.toast(`❌ Không dừng được: ${err.message}`, 'var(--red)');
      render();
    }
  }

  function effectiveAdapterId() {
    return state.selectedAdapter || defaultCliAdapterId || (verifiedAdapters[0]?.adapter_id || '');
  }

  function getAdapterModelsInfo(adapterId) {
    const cli = cliAdaptersMap.get(adapterId);
    const items = (cli && Array.isArray(cli.available_model_items) && cli.available_model_items.length)
      ? cli.available_model_items
      : ((cli && Array.isArray(cli.available_models) ? cli.available_models : []).map((m) => ({ id: m, label: m, source: 'fallback', is_default: false })));
    const cliDefault = (cli && (cli.config?.default_model || cli.cli_default_model)) || '';
    const source = (cli && cli.models_source) || 'fallback';
    const syncedAt = (cli && cli.models_synced_at) || '';
    return { items, cliDefault, source, syncedAt };
  }

  function pickDistinctModel(adapterId, usedKeys) {
    const info = getAdapterModelsInfo(adapterId);
    const aidLow = String(adapterId || '').toLowerCase();
    const isCodexCli = aidLow === 'codex_local';
    const is9Router = aidLow === 'custom_api_9router' || aidLow.includes('9router');
    const ordered = [];
    if (isCodexCli) {
      ordered.push('gpt-6.3-astra');
    } else if (is9Router) {
      ordered.push('cx/gpt-6.3-astra');
    }
    if (info.cliDefault && !ordered.includes(info.cliDefault)) ordered.push(info.cliDefault);
    for (const it of info.items) {
      if (!it.id || ordered.includes(it.id)) continue;
      const low = String(it.id).toLowerCase();
      if (isCodexCli && low.startsWith('cx/')) continue;
      if (is9Router && (low.includes('auto-review') || low.endsWith('-review'))) continue;
      ordered.push(it.id);
    }
    if (isCodexCli || is9Router) {
      const astra = ordered[0] || (is9Router ? 'cx/gpt-6.3-astra' : 'gpt-6.3-astra');
      usedKeys.add(`${adapterId}::${astra}`);
      return astra;
    }
    for (const mid of ordered) {
      const key = `${adapterId}::${mid}`;
      if (!usedKeys.has(key)) {
        usedKeys.add(key);
        return mid;
      }
    }
    const fallback = ordered[0] || '';
    usedKeys.add(`${adapterId}::${fallback}`);
    return fallback;
  }

  function defaultPlanningExecutor(participants) {
    const list = Array.isArray(participants) ? participants : [];
    const chosen = list.find((p) => p.role === 'pragmatist')
      || list.find((p) => p.is_lead)
      || list[0];
    if (chosen) {
      return {
        participant_id: chosen.id,
        adapter_id: chosen.adapter_id || '',
        model: chosen.model || '',
        name: chosen.name || 'Executor',
      };
    }
    const fallbackAid = verifiedAdapters[0]?.adapter_id || '';
    return {
      participant_id: '',
      adapter_id: fallbackAid,
      model: '',
      name: 'Executor',
    };
  }

  function syncPlanningExecutor(cfg) {
    if (!cfg || !Array.isArray(cfg.participants)) return;
    const raw = cfg.executor;
    if (raw && raw.participant_id) {
      const matched = cfg.participants.find((p) => p.id === raw.participant_id);
      if (matched) {
        cfg.executor = {
          participant_id: matched.id,
          adapter_id: matched.adapter_id,
          model: matched.model || '',
          name: matched.name || 'Executor',
        };
        return;
      }
      cfg.executor = defaultPlanningExecutor(cfg.participants);
      return;
    }
    if (raw && raw.adapter_id && verifiedAdapterIds.has(raw.adapter_id)) {
      cfg.executor = {
        participant_id: '',
        adapter_id: raw.adapter_id,
        model: String(raw.model || ''),
        name: String(raw.name || adapterMeta(raw.adapter_id).label || 'Executor').trim(),
      };
      return;
    }
    cfg.executor = defaultPlanningExecutor(cfg.participants);
  }

  function formatShortModelLabel(adapterId, modelId) {
    const aid = adapterId || effectiveAdapterId();
    const info = getAdapterModelsInfo(aid);
    const raw = String(modelId || '').trim();
    const target = raw || info.cliDefault || '';
    if (target) {
      const hit = info.items.find((it) => it.id === target);
      if (hit && hit.label && hit.label !== hit.id) return hit.label;
      return target.replace(_MODEL_PREFIX_RE, '');
    }
    return adapterMeta(aid).tabLabel || adapterMeta(aid).label || 'Auto';
  }

  function encodeAdapterModelVal(adapterId, modelId) {
    return `${adapterId || ''}::${modelId || ''}`;
  }

  function decodeAdapterModelVal(raw) {
    const s = String(raw || '');
    const sep = s.indexOf('::');
    if (sep < 0) return { adapter_id: s, model: '' };
    return { adapter_id: s.slice(0, sep), model: s.slice(sep + 2) };
  }

  function buildGroupedModelSelectOptions(selectedAid, selectedModel) {
    const curVal = encodeAdapterModelVal(selectedAid, selectedModel);
    return verifiedAdapters.map((a) => {
      const aid = a.adapter_id;
      const am = adapterMeta(aid);
      const info = getAdapterModelsInfo(aid);
      const opts = [];
      const defLabel = info.cliDefault ? info.cliDefault.replace(_MODEL_PREFIX_RE, '') : 'Default';
      const seen = new Set();
      if (info.cliDefault) {
        const v = encodeAdapterModelVal(aid, info.cliDefault);
        const sel = curVal === v || (!selectedModel && selectedAid === aid) ? 'selected' : '';
        opts.push(`<option value="${esc(v)}" ${sel}>${esc(formatShortModelLabel(aid, info.cliDefault))}</option>`);
        seen.add(info.cliDefault);
      } else {
        const v = encodeAdapterModelVal(aid, '');
        opts.push(`<option value="${esc(v)}" ${selectedAid === aid && !selectedModel ? 'selected' : ''}>${esc(defLabel)}</option>`);
      }
      for (const it of info.items) {
        if (!it.id || seen.has(it.id)) continue;
        seen.add(it.id);
        const v = encodeAdapterModelVal(aid, it.id);
        const lbl = it.label && it.label !== it.id ? it.label : it.id.replace(_MODEL_PREFIX_RE, '');
        opts.push(`<option value="${esc(v)}" ${curVal === v ? 'selected' : ''}>${esc(lbl)}</option>`);
      }
      if (selectedAid === aid && selectedModel && !seen.has(selectedModel)) {
        opts.unshift(`<option value="${esc(curVal)}" selected>${esc(selectedModel.replace(_MODEL_PREFIX_RE, ''))}</option>`);
      }
      return `<optgroup label="${esc(am.tabLabel || am.label)}">${opts.join('')}</optgroup>`;
    }).join('');
  }

  function buildDefaultPlanningConfig(desiredCount = 3) {
    const count = Math.max(2, Math.min(3, desiredCount));
    const tierScore = (m, isDef) => {
      const low = String(m || '').toLowerCase();
      let s = isDef ? 40 : 0;
      if (/xhigh|opus|reasoner|\bo3\b/.test(low)) s += 30;
      else if (/-high|pro|sonnet|astra|carbon/.test(low)) s += 24;
      else if (/-medium|sol|terra|neon|gpt-5|gpt-6|gpt-4\.1|grok-3/.test(low)) s += 18;
      if (/-low|-mini|-lite|haiku|flash-lite|minimal/.test(low)) s -= 16;
      else if (low.includes('flash')) s -= 8;
      return s;
    };
    const candidates = [];
    verifiedAdapters.forEach((a, aIdx) => {
      const aid = a.adapter_id;
      const info = getAdapterModelsInfo(aid);
      const aidLow = String(aid || '').toLowerCase();
      let models = [];
      if (info.cliDefault && !_SKIP_AUTO_MODEL_RE.test(info.cliDefault)) models.push(info.cliDefault);
      for (const it of info.items) {
        if (it.id && !models.includes(it.id) && !_SKIP_AUTO_MODEL_RE.test(it.id)) models.push(it.id);
      }
      if (aidLow === 'codex_local') {
        models = models.filter((m) => !m.toLowerCase().startsWith('cx/'));
        if (models.includes('gpt-6.3-astra')) {
          models = ['gpt-6.3-astra', ...models.filter((m) => m !== 'gpt-6.3-astra')];
        }
      } else if (aidLow === 'custom_api_9router' || aidLow.includes('9router')) {
        models = info.cliDefault ? [info.cliDefault] : models.slice(0, 1);
      }
      if (!models.length) {
        candidates.push({ primaryRank: aIdx, score: 0, aid, model: '' });
      } else {
        models.forEach((m, mIdx) => {
          candidates.push({
            primaryRank: mIdx === 0 ? aIdx : aIdx + 100,
            score: tierScore(m, m === info.cliDefault || mIdx === 0),
            aid,
            model: m,
          });
        });
      }
    });

    const chosen = [];
    const usedFam = new Set();
    const usedVar = new Set();
    for (const c of [...candidates].sort((x, y) => (x.primaryRank - y.primaryRank) || (y.score - x.score))) {
      if (chosen.length >= count) break;
      const fam = modelProviderFamily(c.aid, c.model);
      const vk = modelVariantKey(c.aid, c.model);
      if (usedFam.has(fam) || usedVar.has(vk)) continue;
      chosen.push(c);
      usedFam.add(fam);
      usedVar.add(vk);
    }
    if (chosen.length < count) {
      for (const c of [...candidates].sort((x, y) => (y.score - x.score) || (x.primaryRank - y.primaryRank))) {
        if (chosen.length >= count) break;
        const vk = modelVariantKey(c.aid, c.model);
        if (usedVar.has(vk)) continue;
        chosen.push(c);
        usedVar.add(vk);
      }
    }
    if (chosen.length === 1) chosen.push({ ...chosen[0] });
    else if (chosen.length === 0) {
      const fb = verifiedAdapters[0]?.adapter_id || '';
      chosen.push({ aid: fb, model: '' }, { aid: fb, model: '' });
    }

    const participants = chosen.slice(0, count).map((c, i) => {
      const roleKey = PLANNING_ROLE_ORDER[i % PLANNING_ROLE_ORDER.length];
      const rm = roleMeta(roleKey);
      return {
        id: `agent_${i + 1}`,
        name: rm.name,
        role: roleKey,
        persona: rm.persona,
        adapter_id: c.aid,
        model: c.model,
        is_lead: i === 0,
      };
    });
    return {
      team_mode: 'auto',
      participants,
      execution_mode: 'parallel_opening',
      stop_policy: 'consensus',
      auto_execute: false,
      executor: defaultPlanningExecutor(participants),
      executor_permission_mode: 'auto',
      max_review_cycles: 3,
    };
  }

  function ensureValidPlanningConfig(rawCfg, { preserveSavedParticipants = false } = {}) {
    const base = buildDefaultPlanningConfig(3);
    if (!rawCfg || typeof rawCfg !== 'object') return base;
    const isCustom = rawCfg.team_mode === 'custom';
    // Migrate legacy persisted configs (missing team_mode) cleanly into zero-setup auto mode.
    if (!isCustom && !preserveSavedParticipants) {
      return {
        ...base,
        team_mode: 'auto',
        max_review_cycles: Number.isFinite(Number(rawCfg.max_review_cycles))
          ? Math.max(1, Math.min(5, Math.round(Number(rawCfg.max_review_cycles))))
          : 3,
      };
    }
    if (!Array.isArray(rawCfg.participants) || rawCfg.participants.length < 2) {
      return base;
    }
    const fallbackAid = verifiedAdapters[0]?.adapter_id || '';
    const participants = rawCfg.participants.slice(0, 3).map((p, idx) => {
      const aid = verifiedAdapterIds.has(p.adapter_id) ? p.adapter_id : fallbackAid;
      const roleKey = PLANNING_ROLES[p.role] ? p.role : PLANNING_ROLE_ORDER[idx % PLANNING_ROLE_ORDER.length];
      const rm = roleMeta(roleKey);
      return {
        id: p.id || `agent_${idx + 1}`,
        name: (p.name || rm.name).trim() || rm.name,
        role: roleKey,
        persona: p.persona || rm.persona,
        adapter_id: aid,
        model: aid === p.adapter_id ? String(p.model || '') : '',
        is_lead: false,
      };
    });
    const archIdx = participants.findIndex((p) => p.role === 'architect');
    if (participants.length) participants[archIdx >= 0 ? archIdx : 0].is_lead = true;
    const execMode = rawCfg.execution_mode === 'sequential' ? 'sequential' : 'parallel_opening';
    const rawCycles = Number(rawCfg.max_review_cycles ?? rawCfg.max_fix_rounds ?? 3);
    const maxReviewCycles = Number.isFinite(rawCycles) ? Math.max(1, Math.min(5, Math.round(rawCycles))) : 3;
    const cfg = {
      team_mode: isCustom ? 'custom' : 'auto',
      participants,
      execution_mode: execMode,
      stop_policy: 'consensus',
      auto_execute: false,
      executor: rawCfg.executor ? { ...rawCfg.executor } : defaultPlanningExecutor(participants),
      executor_permission_mode: 'auto',
      max_review_cycles: maxReviewCycles,
    };
    syncPlanningExecutor(cfg);
    return cfg;
  }

  function countDistinctPlanningModels(participants) {
    const keys = new Set(
      (participants || []).map((p) => {
        const mInfo = getAdapterModelsInfo(p.adapter_id);
        const effModel = p.model || mInfo.cliDefault || '';
        return modelVariantKey(p.adapter_id, effModel);
      })
    );
    return keys.size;
  }

  state.planningConfig = ensureValidPlanningConfig(_UI_PERSIST.planningConfig);

  function restoreModelForCurrentAdapter() {
    const aid = effectiveAdapterId();
    const saved = _UI_PERSIST.modelsByAdapter[aid] || '';
    const { items } = getAdapterModelsInfo(aid);
    if (saved && items.some((it) => it.id === saved)) {
      state.selectedModel = saved;
    } else {
      state.selectedModel = '';
    }
  }
  restoreModelForCurrentAdapter();

  // Validate persisted conversation still exists
  if (state.activeConvId && !state.conversations.some((c) => c.id === state.activeConvId)) {
    state.activeConvId = null;
  }

  // If embedded in Project Workspace tab, normalize project_slug on conversations
  if (fixedProjectSlug) {
    state.conversations = state.conversations.map((c) => ({ ...c, project_slug: c.project_slug || fixedProjectSlug }));
    if (!state.activeConvId && initialConvId !== '__new__' && state.conversations.length) {
      state.activeConvId = state.conversations[0].id;
    }
  }

  function composerPermission() {
    if (state.workflowMode === 'plan') {
      return state.planEngine === 'multi' && state.planAutoExecute ? 'auto' : 'review';
    }
    if (state.workflowMode === 'goal' && state.selectedMode === 'review') return 'auto';
    return normalizeChatMode(state.selectedMode);
  }

  function currentProjectObj() {
    return projectMap.get(state.selectedProject) || null;
  }

  function syncPersist() {
    if (typeof onConvChange === 'function') {
      try { onConvChange(state.activeConvId); } catch (_) {}
    }
    if (!isEmbedded && !workspaceDock) {
      _UI_PERSIST.activeConvId = state.activeConvId;
      _UI_PERSIST.selectedProject = state.selectedProject;
      _UI_PERSIST.selectedAdapter = state.selectedAdapter;
      _UI_PERSIST.selectedMode = state.selectedMode === 'review' ? 'review' : 'auto';
      _UI_PERSIST.planEngine = normalizePlanEngine(state.planEngine);
      _UI_PERSIST.goalMaxIterations = Number(state.goalConfig?.maxIterations || 5);
      _UI_PERSIST.planningConfig = state.planningConfig;
      _UI_PERSIST.threadsCollapsed = state.threadsCollapsed;
      _savePrefs(_UI_PERSIST);
      const homeUrl = isUnifiedHome ? '/' : '/agent-chat';
      const targetUrl = state.activeConvId
        ? `/agent-chat/${encodeURIComponent(state.activeConvId)}`
        : homeUrl;
      const curPath = window.location.pathname;
      const onChatOrHome = curPath === '/' || curPath.startsWith('/agent-chat');
      if (onChatOrHome && curPath !== targetUrl) {
        try { window.history.replaceState({ url: targetUrl }, '', targetUrl); } catch (_) {}
      }
    }
  }

  async function refreshDashboardData({ silent = false } = {}) {
    if (!isUnifiedHome || state.isRefreshingDashboard) return;
    state.isRefreshingDashboard = true;
    if (!silent) render();
    try {
      const [sumData, pRes] = await Promise.all([
        fetchDashboardSummary().catch(() => null),
        apiJson('/api/projects').catch(() => ({ status: 0, data: null })),
      ]);
      if (sumData && sumData.ok) {
        dashboardSummary = sumData;
      }
      if (Array.isArray(pRes.data)) {
        projectList = buildProjectRegistry(pRes.data, dashboardSummary);
        projectMap = new Map(projectList.map((p) => [p.name, p]));
      }
      await refreshConversationsList();
      if (!silent && typeof window.toast === 'function') {
        window.toast('✅ Dashboard refreshed');
      }
    } catch (_) {
      // Non-fatal
    } finally {
      state.isRefreshingDashboard = false;
      if (!state.disposed) render();
    }
  }

  async function savePlanningConfigIfActive() {
    if (!state.activeConvId || state.workflowMode !== 'plan') return;
    try {
      await apiJson(`/api/conversations/${encodeURIComponent(state.activeConvId)}/planning-config`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          planning_config: state.planningConfig,
        }),
      });
    } catch (_) {
      // Non-fatal; config is also submitted with the next message
    }
  }

  async function refreshConversationsList() {
    const url = fixedProjectSlug
      ? `/api/projects/${encodeURIComponent(fixedProjectSlug)}/conversations?limit=100`
      : '/api/conversations?limit=250';
    const { data } = await apiJson(url);
    if (data && data.ok) {
      state.conversations = (data.conversations || []).map((c) => ({
        ...c,
        project_slug: c.project_slug || fixedProjectSlug || '',
      }));
      if (data.active_jobs_by_conv && typeof data.active_jobs_by_conv === 'object') {
        state.runningJobsByConv = new Map(Object.entries(data.active_jobs_by_conv));
      }
    }
  }

  async function loadDetail(convId, { keepPolling = false } = {}) {
    const detailSeq = ++state.detailSeq;
    if (!keepPolling && state.autoDraftConvId && state.autoDraftConvId !== convId) {
      state.draftText = '';
      state.autoDraftConvId = null;
    }
    if (!convId) {
      stopJobPolling();
      state.activeDetail = null;
      state.activeJob = null;
      state.isSending = false;
      state.isCancelling = false;
      return;
    }
    const { data } = await apiJson(`/api/conversations/${encodeURIComponent(convId)}`);
    if (detailSeq !== state.detailSeq || state.disposed || isStaleMount() || state.activeConvId !== convId) {
      return;
    }
    if (data && data.ok) {
      if (!keepPolling && state.activeDetail?.conversation?.id !== convId && state.draftsByThread.has(convId)) {
        state.draftText = state.draftsByThread.get(convId);
        state.draftsByThread.delete(convId);
      }
      state.activeDetail = data;
      const matched = state.conversations.find((c) => c.id === convId);
      if (matched && matched.project_slug && !fixedProjectSlug) {
        state.selectedProject = matched.project_slug;
      }
      if (!keepPolling) {
        state.planAutoExecute = false;
        if (state.selectedMode === 'turbo') state.selectedMode = 'auto';
        if (isContainerVisible()) {
          markConvSeen(convId, matched?.last_completed_at || '');
        }
        state.optimisticHumanText = '';
        const conv = data.conversation || {};
        const msgs = Array.isArray(data.messages) ? data.messages : [];
        const hasTurns = msgs.some((m) => m?.sender === 'human' || m?.sender === 'agent');
        const hasActiveJob = Boolean(data.active_job && (data.active_job.status === 'running' || data.active_job.status === 'cancelling'));
        const activeJobIsStandard = Boolean(hasActiveJob && data.active_job.mode !== 'planning');
        const lastTurnMsg = [...msgs].reverse().find((m) => m?.sender === 'human' || m?.sender === 'agent');
        const lastTurnKind = lastTurnMsg?.metadata?.kind || '';
        const lastTurnIsStandard = Boolean(
          lastTurnMsg
          && lastTurnKind !== 'resource_drift_kickoff'
          && lastTurnKind !== 'resource_apply_kickoff'
          && lastTurnMsg?.metadata?.mode !== 'planning'
          && !lastTurnMsg?.metadata?.phase
          && Boolean(lastTurnMsg?.metadata?.execution_mode)
        );
        if (activeJobIsStandard || lastTurnIsStandard) {
          const selection = activeJobIsStandard ? data.active_job : lastTurnMsg;
          if (verifiedAdapterIds.has(selection.adapter_id)) {
            state.selectedAdapter = selection.adapter_id;
            const lastModel = selection.metadata?.failover_from
              ? selection.metadata.failover_from.split('/').slice(1).join('/')
              : selection.model;
            const model = selection.adapter_id === 'codex_local' ? lastModel?.replace(/^cx\//, '') : lastModel;
            state.selectedModel = model && model !== '(default)' ? model : '';
          }
        }
        if (conv.planning_config && Array.isArray(conv.planning_config.participants) && conv.planning_config.participants.length >= 2) {
          state.planningConfig = ensureValidPlanningConfig(conv.planning_config, { preserveSavedParticipants: hasTurns });
        }
        const hasUnstartedPlaybook = !hasTurns && msgs.some(
          (m) => m?.sender === 'system' && (m?.metadata?.kind === 'resource_drift_playbook' || m?.metadata?.kind === 'resource_apply_playbook')
        );
        if (hasActiveJob && data.active_job.mode === 'planning') {
          state.workflowMode = 'plan';
          state.planEngine = 'multi';
          state.planningPanelOpen = false;
        } else if (hasActiveJob && data.active_job.mode === 'goal') {
          state.workflowMode = 'goal';
          state.selectedMode = normalizeChatMode(data.active_job.execution_mode) === 'review' ? 'review' : 'auto';
          state.planningPanelOpen = false;
        } else if (activeJobIsStandard) {
          state.workflowMode = '';
          state.selectedMode = normalizeChatMode(data.active_job.execution_mode) === 'review' ? 'review' : 'auto';
          state.planningPanelOpen = false;
        } else if (hasUnstartedPlaybook) {
          state.workflowMode = 'plan';
          state.planningPanelOpen = false;
        } else {
          // Codex-style unified thread: never lock an existing conversation into Plan/Goal mode!
          state.workflowMode = '';
          if (lastTurnIsStandard) {
            state.selectedMode = normalizeChatMode(lastTurnMsg.metadata.execution_mode) === 'review' ? 'review' : 'auto';
          } else if (lastTurnMsg?.metadata?.mode === 'planning') {
            state.selectedMode = 'review';
          }
          state.planningPanelOpen = false;
        }
        if (!hasTurns && !state.draftText.trim()) {
          const pbMsg = [...msgs].reverse().find(
            (m) => m?.sender === 'system' && (m?.metadata?.kind === 'resource_drift_playbook' || m?.metadata?.kind === 'resource_apply_playbook')
          );
          const pendingKickoff = String(pbMsg?.metadata?.kickoff_prompt || '').trim();
          if (pendingKickoff) {
            state.draftText = pendingKickoff;
            state.autoDraftConvId = convId;
          }
        }
      }
      if (!keepPolling) {
        if (data.active_job && (data.active_job.status === 'running' || data.active_job.status === 'cancelling')) {
          const isNewJob = state.activeJob?.job_id !== data.active_job.job_id;
          state.activeJob = data.active_job;
          state.runningJobsByConv.set(convId, {
            job_id: data.active_job.job_id,
            status: data.active_job.status,
            mode: data.active_job.mode || 'standard',
            stage: data.active_job.stage || '',
          });
          state.streamText = String(data.active_job.stream_text || '');
          state.streamThoughts = String(data.active_job.stream_thoughts || '');
          state.toolEvents = Array.isArray(data.active_job.tool_events) ? data.active_job.tool_events : [];
          if (isNewJob) state.toolEventsExpanded = false;
          state.queuedCount = Number(data.active_job.queued_count || 0);
          state.isSending = true;
          state.isCancelling = data.active_job.status === 'cancelling';
          connectJobStream(convId, data.active_job.job_id);
        } else {
          state.runningJobsByConv.delete(convId);
          if (state.activeJob || state.isSending || state.isCancelling) {
            stopJobPolling();
            state.activeJob = null;
            state.streamText = '';
            state.streamThoughts = '';
            state.toolEvents = [];
            state.toolEventsExpanded = false;
            state.queuedCount = 0;
            state.isSending = false;
            state.isCancelling = false;
          }
        }
      }
    } else if (!keepPolling) {
      stopJobPolling();
      state.activeDetail = null;
      state.activeConvId = null;
      state.activeJob = null;
      state.isSending = false;
      state.isCancelling = false;
      if (state.autoDraftConvId) {
        state.draftText = '';
        state.autoDraftConvId = null;
      }
    }
  }

  function groupConversationsByProject() {
    const q = state.searchQuery.trim().toLowerCase();
    const filtered = state.conversations.filter((c) => {
      if (!q) return true;
      return (
        String(c.title || '').toLowerCase().includes(q) ||
        String(c.project_slug || '').toLowerCase().includes(q) ||
        projectDisplayName(c.project_slug).toLowerCase().includes(q)
      );
    });

    const groups = new Map();
    for (const c of filtered) {
      const slug = c.project_slug || fixedProjectSlug || 'unknown';
      if (!groups.has(slug)) groups.set(slug, []);
      groups.get(slug).push(c);
    }

    // Always pin SoftwareFactory + manifest-pinned factories at top in multi-project chat
    if (!fixedProjectSlug) {
      const pinnedList = projectList.filter((p) => p && isPinnedProject(p.name));
      for (const p of pinnedList) {
        const labelLow = projectDisplayName(p.name).toLowerCase();
        if (!q || p.name.toLowerCase().includes(q) || labelLow.includes(q)) {
          if (!groups.has(p.name)) {
            groups.set(p.name, []);
          }
        }
      }
    }

    // Ensure currently selected project is visible even when it has 0 threads (if no search filter)
    if (!q && state.selectedProject && !groups.has(state.selectedProject)) {
      groups.set(state.selectedProject, []);
    }

    // Sort groups: pinned projects ALWAYS first in exact pin_order (1 -> 2 -> 3), then most recent updated_at
    return Array.from(groups.entries()).sort((a, b) => {
      if (!fixedProjectSlug) {
        const aPin = isPinnedProject(a[0]);
        const bPin = isPinnedProject(b[0]);
        if (aPin && !bPin) return -1;
        if (bPin && !aPin) return 1;
        if (aPin && bPin) {
          const oa = pinnedOrderOf(a[0]);
          const ob = pinnedOrderOf(b[0]);
          if (oa !== ob) return oa - ob;
          return a[0].localeCompare(b[0]);
        }
      }
      const aTs = a[1][0]?.updated_at || '';
      const bTs = b[1][0]?.updated_at || '';
      if (aTs !== bTs) return bTs.localeCompare(aTs);
      return a[0].localeCompare(b[0]);
    });
  }

  function buildPlanningPanelHtml() {
    const cfg = state.planningConfig || buildDefaultPlanningConfig(3);
    syncPlanningExecutor(cfg);
    const participants = cfg.participants || [];
    const isCustom = cfg.team_mode === 'custom';
    const distinctCount = countDistinctPlanningModels(participants);
    const allDistinct = distinctCount >= participants.length;
    const autoExec = state.planAutoExecute;
    const maxCycles = Math.max(1, Math.min(5, Number(cfg.max_review_cycles || 3)));

    const autoPreviewHtml = participants.map((p) => {
      const rm = roleMeta(p.role);
      const mLbl = formatShortModelLabel(p.adapter_id, p.model);
      return `
        <div class="ag-plan-auto-row">
          <span class="ag-plan-auto-role">
            <span class="ag-role-dot" style="background:${esc(rm.color)}" aria-hidden="true"></span>
            <strong>${esc(rm.name)}</strong>
            ${p.is_lead ? '<span class="ag-plan-lead-tag">Lead</span>' : ''}
          </span>
          <span class="ag-plan-auto-model">
            ${renderAdapterBadgeIcon(p.adapter_id)}
            <span>${esc(mLbl)}</span>
          </span>
        </div>
      `;
    }).join('');

    const customRowsHtml = participants.map((p, idx) => {
      const rm = roleMeta(p.role);
      const roleOpts = PLANNING_ROLE_ORDER.map((rk) => {
        const meta = roleMeta(rk);
        return `<option value="${esc(rk)}" ${p.role === rk ? 'selected' : ''}>${esc(meta.name)}</option>`;
      }).join('');
      const modelOpts = buildGroupedModelSelectOptions(p.adapter_id, p.model);
      return `
        <div class="ag-plan-row-compact">
          <div class="ag-plan-role-cell">
            <span class="ag-role-dot" style="background:${esc(rm.color)}" aria-hidden="true"></span>
            <select class="ag-chip-select" data-plan-role="${idx}" aria-label="Role for agent ${idx + 1}">
              ${roleOpts}
            </select>
          </div>
          <select class="ag-chip-select ag-plan-model-unified" data-plan-adapter-model="${idx}" aria-label="Model for agent ${idx + 1}">
            ${modelOpts || '<option value="">Chưa có CLI verified</option>'}
          </select>
          ${participants.length > 2 ? `<button type="button" class="ag-icon-btn" data-plan-remove="${idx}" title="Bỏ agent" aria-label="Remove agent ${idx + 1}" style="width:24px;height:24px">${ICONS.close}</button>` : ''}
        </div>
      `;
    }).join('');

    const cycleOpts = [1, 2, 3, 5].map((n) => (
      `<option value="${n}" ${maxCycles === n ? 'selected' : ''}>Tối đa ${n} vòng</option>`
    )).join('');

    const engine = normalizePlanEngine(state.planEngine);
    const isSingleEngine = engine === 'single';
    const effAid = effectiveAdapterId();
    const activeModelLbl = formatShortModelLabel(effAid, state.selectedModel);

    return `
      <div class="ag-plan-panel ag-plan-panel-slim" id="ag-plan-panel">
        <div class="ag-plan-panel-head">
          <div class="ag-plan-engine-seg" role="radiogroup" aria-label="Plan engine">
            <button type="button" class="ag-plan-seg-btn ${!isSingleEngine ? 'active' : ''}" data-plan-engine="multi" aria-pressed="${!isSingleEngine ? 'true' : 'false'}">
              ${ICONS.users}<span>Multi (${participants.length} model)</span>
            </button>
            <button type="button" class="ag-plan-seg-btn ${isSingleEngine ? 'active' : ''}" data-plan-engine="single" aria-pressed="${isSingleEngine ? 'true' : 'false'}">
              ${ICONS.planDoc}<span>1 model</span>
            </button>
          </div>
          ${!isSingleEngine ? `
            <div class="ag-plan-controls">
              <label class="ag-plan-custom-toggle" for="ag-plan-team-custom">
                <input type="checkbox" id="ag-plan-team-custom" ${isCustom ? 'checked' : ''}>
                <span>Tùy chỉnh</span>
              </label>
              ${isCustom && participants.length < 3 ? `<button type="button" class="ag-ghost-btn" id="ag-plan-add-agent" style="height:24px;font-size:11.5px;padding:0 8px">+ Thêm</button>` : ''}
              <button type="button" class="ag-icon-btn ${state.isSyncingModels ? 'ag-sync-spin' : ''}" id="ag-sync-models" ${state.isSyncingModels ? 'disabled' : ''} title="Đồng bộ danh sách model từ CLI" aria-label="Sync models from CLI" style="width:24px;height:24px">
                ${ICONS.refresh}
              </button>
            </div>
          ` : ''}
        </div>
        ${isSingleEngine ? `
          <div class="ag-plan-single-hint">
            <span>Dùng trực tiếp <strong>${esc(activeModelLbl)}</strong> ở chế độ chỉ đọc (giống <code>/plan</code> của Codex): phân tích codebase, hỏi làm rõ nếu cần và chốt kế hoạch triển khai.</span>
          </div>
        ` : `
          ${isCustom
            ? `<div class="ag-plan-roster">${customRowsHtml}</div>`
            : `<div class="ag-plan-auto-list">${autoPreviewHtml}</div>`
          }
          <div class="ag-plan-slim-foot">
            <span class="ag-diversity-pill ${allDistinct ? 'ok' : 'warn'}">
              ${isCustom
                ? (allDistinct ? `✓ ${distinctCount} model khác nhau` : `⚠️ Trùng họ model (${distinctCount}/${participants.length})`)
                : '✓ Tự chọn model khác họ, tránh cooldown & tự co giãn song song/tuần tự'
              }
            </span>
            <div class="ag-plan-autoexec-inline">
              <label class="ag-plan-autoexec-toggle" for="ag-plan-auto-exec">
                <input type="checkbox" id="ag-plan-auto-exec" ${autoExec ? 'checked' : ''}>
                <span>Tự triển khai bằng Auto sau đồng thuận (chỉ lượt này)</span>
              </label>
              ${autoExec ? `<select class="ag-plan-mini-select" id="ag-plan-max-cycles" aria-label="Max review cycles">${cycleOpts}</select>` : ''}
            </div>
          </div>
        `}
      </div>
    `;
  }

  function buildGoalBarHtml() {
    const activeGoalRunning = Boolean(state.isSending && state.activeJob?.mode === 'goal');
    if (activeGoalRunning) {
      const iter = Number(state.activeJob?.goal_iteration || 1);
      const maxIters = Number(state.activeJob?.goal_max_iterations || state.goalConfig.maxIterations || 5);
      const goalStage = state.activeJob?.stage || 'Đang thực thi & kiểm chứng...';
      return `
        <div class="ag-goal-bar is-running" id="ag-goal-live-bar" role="status">
          <div class="ag-goal-bar-left">
            <span class="ag-goal-live-icon" aria-hidden="true">${ICONS.target}</span>
            <span class="ag-goal-iter-pill" id="ag-goal-live-iter">Vòng ${iter}/${maxIters}</span>
            <span class="ag-goal-live-stage" id="ag-goal-live-stage" title="${esc(goalStage)}">${esc(goalStage)}</span>
          </div>
          <button type="button" class="ag-goal-stop-btn" id="ag-goal-bar-stop" ${state.isCancelling ? 'disabled' : ''}>${state.isCancelling ? 'Đang dừng...' : '⏹ Dừng Goal'}</button>
        </div>
      `;
    }
    if (state.workflowMode !== 'goal') return '';
    const maxIters = Math.max(1, Math.min(10, Number(state.goalConfig?.maxIterations || 5)));
    const iterOpts = [3, 5, 8, 10].map((n) => (
      `<option value="${n}" ${maxIters === n ? 'selected' : ''}>Tối đa ${n} vòng</option>`
    )).join('');
    return `
      <div class="ag-goal-bar" id="ag-goal-config-bar">
        <span class="ag-goal-tag">${ICONS.target}<span>Goal</span></span>
        <input
          type="text"
          id="ag-goal-criteria"
          class="ag-goal-criteria-input"
          value="${esc(state.goalConfig?.successCriteria || '')}"
          placeholder="Tiêu chí hoàn thành (tùy chọn — VD: pytest pass 100%, không lỗi console)"
          aria-label="Goal success criteria"
        >
        <select id="ag-goal-max-iters" class="ag-plan-mini-select" aria-label="Max goal iterations">${iterOpts}</select>
        <button type="button" class="ag-icon-btn" id="ag-goal-exit" title="Thoát Goal Mode" aria-label="Exit Goal mode" style="width:22px;height:22px">${ICONS.close}</button>
      </div>
    `;
  }

  function buildComposerPopoverHtml() {
    const pop = state.composerPopover;
    if (!pop) return '';
    if (pop === 'plus') {
      return `
        <div class="ag-composer-popover" id="ag-composer-popover" role="menu">
          <button type="button" class="ag-cpop-item" id="ag-cpop-attach">
            ${ICONS.paperclip}<span>Đính kèm file / ảnh...</span>
          </button>
          ${state.activeConvId ? `
            <button type="button" class="ag-cpop-item" id="ag-cpop-compact">
              ${ICONS.layers}<span>Nén ngữ cảnh (/compact)</span>
            </button>
          ` : ''}
        </div>
      `;
    }
    if (pop === 'model') {
      const isAuto = !state.selectedAdapter && !state.selectedModel;
      const effAid = effectiveAdapterId();
      const autoSub = effAid ? formatShortModelLabel(effAid, '') : 'Policy Default';
      const groupsHtml = verifiedAdapters.map((a) => {
        const aid = a.adapter_id;
        const am = adapterMeta(aid);
        const info = getAdapterModelsInfo(aid);
        const seen = new Set();
        const rows = [];
        const addRow = (mid, label) => {
          if (mid && seen.has(mid)) return;
          if (mid) seen.add(mid);
          const isSel = !isAuto && state.selectedAdapter === aid && (
            mid ? (state.selectedModel === mid || (!state.selectedModel && mid === info.cliDefault)) : !state.selectedModel
          );
          rows.push(`
            <button type="button" class="ag-cpop-item ${isSel ? 'is-selected' : ''}" data-cpop-pick-adapter="${esc(aid)}" data-cpop-pick-model="${esc(mid)}">
              <span class="ag-cpop-check">${isSel ? '✓' : ''}</span>
              <span class="ag-cpop-label">${esc(label)}</span>
            </button>
          `);
        };
        if (info.cliDefault) {
          addRow(info.cliDefault, formatShortModelLabel(aid, info.cliDefault));
        } else {
          addRow('', 'Default');
        }
        for (const it of info.items) {
          if (!it.id) continue;
          const lbl = it.label && it.label !== it.id ? it.label : it.id.replace(_MODEL_PREFIX_RE, '');
          addRow(it.id, lbl);
        }
        return `
          <div class="ag-cpop-group">
            <div class="ag-cpop-group-head">${renderAdapterBadgeIcon(aid)}<span>${esc(am.tabLabel || am.label)}</span></div>
            ${rows.join('')}
          </div>
        `;
      }).join('');
      return `
        <div class="ag-composer-popover ag-composer-popover-model" id="ag-composer-popover" role="menu">
          <div class="ag-cpop-head">
            <span>Chọn Model</span>
            <button type="button" class="ag-icon-btn ${state.isSyncingModels ? 'ag-sync-spin' : ''}" id="ag-sync-models" ${state.isSyncingModels ? 'disabled' : ''} title="Đồng bộ danh sách model từ CLI" aria-label="Sync models from CLI" style="width:22px;height:22px">
              ${ICONS.refresh}
            </button>
          </div>
          <div class="ag-cpop-scroll">
            <button type="button" class="ag-cpop-item ${isAuto ? 'is-selected' : ''}" data-cpop-pick-adapter="" data-cpop-pick-model="">
              <span class="ag-cpop-check">${isAuto ? '✓' : ''}</span>
              <span class="ag-cpop-label"><strong>Auto</strong> <span class="ag-cpop-sub">· ${esc(autoSub)}</span></span>
            </button>
            ${groupsHtml}
          </div>
        </div>
      `;
    }
    return '';
  }

  function buildComposerHtml() {
    const proj = currentProjectObj();
    const branch = proj?.git_branch || '';
    const isPlanWorkflow = state.workflowMode === 'plan';
    const isGoalWorkflow = state.workflowMode === 'goal';
    const planEngine = normalizePlanEngine(state.planEngine);
    const isMultiPlan = isPlanWorkflow && planEngine === 'multi';
    const curPermMode = normalizeChatMode(state.selectedMode);
    const effAid = effectiveAdapterId();
    const isAutoModel = !state.selectedAdapter && !state.selectedModel;
    const shortModelLbl = formatShortModelLabel(effAid, state.selectedModel);
    const modelBtnText = isAutoModel ? `Auto · ${shortModelLbl}` : shortModelLbl;
    const modelBtnTitle = isAutoModel
      ? `Model tự động (${adapterMeta(effAid).label} · ${shortModelLbl}) — bấm để đổi`
      : `${adapterMeta(effAid).label} · ${state.selectedModel || shortModelLbl}`;

    const pinnedItems = projectList.filter((p) => p && isPinnedProject(p.name));
    const activeItems = projectList.filter((p) => p && !isPinnedProject(p.name) && p.status === 'active');
    const otherItems = projectList.filter((p) => p && !isPinnedProject(p.name) && p.status !== 'active');
    const projOptionsHtml = [
      pinnedItems.length
        ? `<optgroup label="Pinned">${pinnedItems.map((p) => `<option value="${esc(p.name)}" ${p.name === state.selectedProject ? 'selected' : ''}>${esc(projectDisplayName(p.name))}</option>`).join('')}</optgroup>`
        : '',
      activeItems.length
        ? `<optgroup label="Active Projects">${activeItems.map((p) => `<option value="${esc(p.name)}" ${p.name === state.selectedProject ? 'selected' : ''}>${esc(projectDisplayName(p.name))}</option>`).join('')}</optgroup>`
        : '',
      otherItems.length
        ? `<optgroup label="Paused / Archived">${otherItems.map((p) => `<option value="${esc(p.name)}" ${p.name === state.selectedProject ? 'selected' : ''}>${esc(projectDisplayName(p.name))} (${esc(p.status)})</option>`).join('')}</optgroup>`
        : '',
    ].join('');

    const projMetaTip = [
      branch ? `Branch: ${branch}` : '',
      Number(proj?.git_dirty || 0) > 0 ? `${proj.git_dirty} file chưa commit` : '',
      (! (state.selectedProject === FACTORY_PROJECT_SLUG) && proj?.health_score != null) ? `Health: ${proj.health_score}/100` : '',
    ].filter(Boolean).join(' · ');

    const isSelectedPinned = isPinnedProject(state.selectedProject);
    const projectControl = fixedProjectSlug
      ? `<span class="ag-ctx-item" title="${esc(projMetaTip)}">${ICONS.folder}<span>${esc(projectDisplayName(fixedProjectSlug))}</span></span>`
      : `
        <span class="ag-ctx-item ${isSelectedPinned ? 'is-pinned' : ''}" title="${esc(projMetaTip || 'Chọn project')}">
          ${isSelectedPinned ? ICONS.pin : ICONS.folder}
          <select id="ag-proj-select" class="ag-chip-select" aria-label="Select project">
            ${projOptionsHtml}
          </select>
        </span>
      `;

    const planCfg = state.planningConfig || buildDefaultPlanningConfig(3);
    const planParticipants = planCfg.participants || [];
    const planIsCustom = planCfg.team_mode === 'custom';
    const planAutoExec = state.planAutoExecute;
    const planSummaryText = `${planIsCustom ? 'Tùy chỉnh' : 'Multi'} (${planParticipants.length})${planAutoExec ? ' · Chạy Auto' : ''}`;

    const isFactorySelected = state.selectedProject === FACTORY_PROJECT_SLUG;
    const placeholderText = state.isSending && state.activeConvId
      ? 'Đang chạy — gõ tiếp để xếp hàng follow-up...'
      : isPlanWorkflow
        ? (isMultiPlan
          ? (planAutoExec ? 'Mô tả yêu cầu. Sau khi đồng thuận, nhóm sẽ tự triển khai bằng Auto.' : 'Mô tả bài toán để nhóm lập kế hoạch và phản biện ở chế độ chỉ đọc...')
          : 'Mô tả yêu cầu lập kế hoạch (1 model · chỉ đọc)...')
        : isGoalWorkflow
          ? 'Đặt mục tiêu để agent thực thi và tự kiểm tra trong giới hạn số vòng đã chọn...'
          : isFactorySelected
            ? 'Hỏi hoặc giao việc cho SoftwareFactory... (gõ / lệnh, @ file · Shift+Tab Plan/Goal)'
            : `Hỏi hoặc giao việc cho ${projectDisplayName(state.selectedProject) || 'project'}... (gõ / lệnh, @ file · Shift+Tab Plan/Goal)`;

    const standaloneCtxBar = !fixedProjectSlug
      ? `
        <div class="ag-composer-ctx">
          <div class="ag-ctx-left">${projectControl}</div>
        </div>
      `
      : '';

    const attStripHtml = state.pendingAttachments.length
      ? `
        <div class="ag-att-strip" id="ag-att-strip">
          ${state.pendingAttachments.map((a, idx) => `
            <span class="ag-att-chip" title="${esc(a.path || a.filename)}">
              <span>📎 ${esc(a.filename)}</span>
              ${a.uploading ? '<span style="opacity:.7">…</span>' : `<span style="opacity:.7">${Math.max(1, Math.round((a.size_bytes || 0) / 1024))}KB</span>`}
              <button type="button" class="ag-att-rm" data-rm-att="${idx}" aria-label="Remove attachment">×</button>
            </span>
          `).join('')}
        </div>
      `
      : '';

    const showEscalate = !isPlanWorkflow && !isGoalWorkflow && !state.isSending && !state.escalateDismissed && hasBigTaskSignal(state.draftText);
    const displayPermMode = composerPermission();
    const permMeta = chatModeMeta(displayPermMode);
    const permOptions = isGoalWorkflow ? ['auto', 'turbo'] : CHAT_MODE_ORDER;
    const composerStateCls = isPlanWorkflow ? 'is-planning' : (isGoalWorkflow ? 'is-goal' : '');

    return `
      <div class="ag-composer-wrap">
        <div class="ag-ac-popup hidden" id="ag-autocomplete" role="listbox"></div>
        ${buildComposerPopoverHtml()}
        <div class="ag-composer ${composerStateCls}" id="ag-composer-card">
          ${standaloneCtxBar}
          ${buildGoalBarHtml()}
          ${isPlanWorkflow && state.planningPanelOpen ? buildPlanningPanelHtml() : ''}
          ${attStripHtml}
          <div class="ag-composer-body">
            <textarea
              id="ag-textarea"
              class="ag-textarea"
              rows="1"
              aria-label="Message input"
              placeholder="${esc(placeholderText)}"
            >${esc(state.draftText)}</textarea>
              <small data-chat-size hidden></small>
          </div>
          <div class="ag-composer-bar ${workspaceDock ? 'is-dock' : ''}">
            <div class="ag-bar-left">
              <button type="button" class="ag-icon-btn ${state.composerPopover === 'plus' ? 'active' : ''}" id="ag-composer-plus" title="Đính kèm file / ảnh" aria-label="Add attachment or action">
                ${ICONS.plus}
              </button>
              <input type="file" id="ag-file-input" multiple style="display:none">
              ${isMultiPlan ? `
                <button type="button" class="ag-plan-summary-btn" id="ag-toggle-plan-panel" title="Chọn Multi-model hoặc 1 model, tùy chỉnh đội Planning">
                  <span class="ag-plan-summary-dots">
                    ${planParticipants.map((p) => `<span class="ag-role-dot" style="background:${esc(roleMeta(p.role).color)}"></span>`).join('')}
                  </span>
                  <span class="ag-plan-summary-text">${esc(planSummaryText)}</span>
                  <span style="flex-shrink:0;color:var(--ag-text-muted)">${state.planningPanelOpen ? '▴' : '▾'}</span>
                </button>
              ` : `
                <button type="button" class="ag-model-pill-btn ${state.composerPopover === 'model' ? 'active' : ''}" id="ag-composer-model-btn" title="${esc(modelBtnTitle)}" aria-label="Select model">
                  ${renderAdapterBadgeIcon(effAid)}
                  <span class="ag-model-pill-text">${esc(modelBtnText)}</span>
                  <span class="ag-model-pill-caret" aria-hidden="true">▾</span>
                </button>
              `}
              <span class="ag-bar-sep" aria-hidden="true"></span>
              <div class="ag-wf-pills" role="group" aria-label="Workflow modes">
                <button
                  type="button"
                  class="ag-wf-pill is-plan ${isPlanWorkflow ? 'active' : ''}"
                  id="ag-toggle-plan-mode"
                  aria-pressed="${isPlanWorkflow ? 'true' : 'false'}"
                  title="Plan Mode (/plan · Shift+Tab): Lập kế hoạch, mặc định chỉ đọc"
                >
                  ${ICONS.planDoc}<span>Plan</span>
                </button>
                ${isPlanWorkflow && !isMultiPlan ? `
                  <button
                    type="button"
                    class="ag-wf-pill-cfg ${state.planningPanelOpen ? 'active' : ''}"
                    id="ag-toggle-plan-panel"
                    title="Đổi giữa Multi-model và 1 model"
                    aria-label="Configure Plan engine"
                  >1m ▾</button>
                ` : ''}
                <button
                  type="button"
                  class="ag-wf-pill is-goal ${isGoalWorkflow ? 'active' : ''}"
                  id="ag-toggle-goal-mode"
                  aria-pressed="${isGoalWorkflow ? 'true' : 'false'}"
                  title="Goal Mode (/goal · Shift+Tab): Tự động thực thi → kiểm chứng → lặp đến khi đạt mục tiêu"
                >
                  ${ICONS.target}<span>Goal</span>
                </button>
              </div>
            </div>
            <div class="ag-bar-right">
              <div class="ag-mode-wrap ${esc(permMeta.cssClass)} ${isPlanWorkflow && !planAutoExec ? 'is-locked-ro' : ''}" title="${isPlanWorkflow ? (planAutoExec ? 'Tự triển khai bằng Auto sau đồng thuận, chỉ lượt này' : 'Plan chỉ đọc. Tắt Plan để dùng lại ' + esc(chatModeMeta(curPermMode).label)) : esc(permMeta.label) + ': ' + esc(permMeta.desc)}">
                ${chatModeIcon(displayPermMode)}
                <select id="ag-mode-select" class="ag-chip-select" aria-label="Select execution mode" ${isPlanWorkflow ? 'disabled' : ''}>
                  ${permOptions.map((mid) => {
                    const cm = CHAT_MODES[mid];
                    return `<option value="${cm.id}" ${displayPermMode === cm.id ? 'selected' : ''}>${esc(cm.label)}</option>`;
                  }).join('')}
                </select>
              </div>
              <div class="ag-send-slot">
                ${state.isSending && state.activeJob
                  ? `
                    <button type="button" class="ag-send-btn is-queue" id="ag-queue-btn" title="Xếp hàng tin nhắn tiếp theo (Enter)" aria-label="Queue follow-up">${ICONS.arrowRight}</button>
                    <button type="button" class="ag-send-btn is-stop" id="ag-stop-btn" ${state.isCancelling ? 'disabled' : ''} aria-label="Stop generation" title="Dừng xử lý">${ICONS.stopSquare}</button>
                  `
                  : `<button type="button" class="ag-send-btn ${isGoalWorkflow ? 'is-goal' : ''}" id="ag-send-btn" ${state.isSending ? 'disabled' : ''} aria-label="Send message" title="Gửi (Enter)">${state.isSending ? '<span class="spinner" style="width:14px;height:14px;border-width:2px;border-color:rgba(255,255,255,.35);border-top-color:#fff"></span>' : ICONS.arrowRight}</button>`
                }
              </div>
            </div>
          </div>
        </div>
        <div class="ag-escalate-row" id="ag-escalate-row" ${showEscalate ? '' : 'hidden'}>
          <button type="button" class="ag-escalate-btn" id="ag-escalate-plan-btn">
            ${ICONS.planDoc}
            <span>Bài toán lớn · Bật Plan Mode ↗</span>
          </button>
          <button type="button" class="ag-escalate-dismiss" id="ag-escalate-dismiss" title="Ẩn gợi ý" aria-label="Dismiss suggestion">×</button>
        </div>
      </div>
    `;
  }

  function buildSidebarGroupsHtml() {
    const groups = groupConversationsByProject();
    let lastPinnedIdx = -1;
    if (!fixedProjectSlug) {
      groups.forEach(([slug], idx) => {
        if (isPinnedProject(slug)) lastPinnedIdx = idx;
      });
    }
    return groups.length
      ? groups.map(([slug, items], idx) => {
          const expanded = _UI_PERSIST.expandedProjects.has(slug) || Boolean(state.searchQuery.trim());
          const visible = expanded ? items : items.slice(0, 5);
          const remaining = items.length - visible.length;
          const isPinned = !fixedProjectSlug && isPinnedProject(slug);
          const isPinnedLast = isPinned && idx === lastPinnedIdx && idx < groups.length - 1;
          return `
            <div class="ag-proj-group ${isPinned ? 'is-pinned-group' : ''} ${isPinnedLast ? 'is-pinned-last' : ''}">
              <div class="ag-proj-header ${slug === state.selectedProject ? 'selected' : ''} ${isPinned ? 'is-pinned' : ''}" data-proj-select="${esc(slug)}" role="button" tabindex="0">
                ${isPinned ? ICONS.pin : ICONS.folder}
                <span class="ag-proj-name">${esc(projectDisplayName(slug))}</span>
                ${isPinned ? '<span class="ag-pin-tag">PIN</span>' : ''}
                <span class="ag-proj-add" data-proj-new="${esc(slug)}" title="Hội thoại mới trong ${esc(projectDisplayName(slug))}">+</span>
              </div>
              <div class="ag-thread-list">
                ${visible.map((c) => {
                  const runMeta = state.runningJobsByConv.get(c.id)
                    || (c.id === state.activeConvId && state.activeJob ? state.activeJob : null);
                  const isRunning = Boolean(runMeta);
                  const isUnreadDone = !isRunning && isConvUnreadCompleted(c);
                  const runTip = isRunning ? `Đang chạy ngầm: ${runMeta.stage || 'Đang xử lý...'}` : '';
                  return `
                  <div class="ag-thread-row ${c.id === state.activeConvId ? 'active' : ''} ${isRunning ? 'is-running' : ''} ${isUnreadDone ? 'has-unread' : ''}">
                    <button type="button" class="ag-thread-item" data-conv-id="${esc(c.id)}" title="${esc(c.title || c.id)}">
                      ${isRunning ? `<span class="ag-thread-running-dot" title="${esc(runTip)}" aria-label="Running in background"></span>` : ''}
                      <span class="ag-thread-title">${esc(c.title || 'New Conversation')}</span>
                      ${isUnreadDone ? `<span class="ag-thread-unread-check" title="Đã hoàn thành — bấm để xem" aria-label="Completed unread">${ICONS.check}</span>` : ''}
                      <span class="ag-thread-time">${esc(formatRelativeTime(c.updated_at))}</span>
                    </button>
                    <div class="ag-thread-hover-actions">
                      <button type="button" class="ag-mini-act" data-rename-conv="${esc(c.id)}" title="Đổi tên" aria-label="Rename conversation">${ICONS.edit}</button>
                      <button type="button" class="ag-mini-act" data-archive-conv="${esc(c.id)}" title="Lưu trữ" aria-label="Archive conversation">${ICONS.archive}</button>
                    </div>
                  </div>
                `;
                }).join('') || '<div style="font-size:11.5px;color:var(--ag-text-muted);padding:4px 8px">Chưa có hội thoại</div>'}
                ${remaining > 0 ? `<button type="button" class="ag-see-all" data-expand-proj="${esc(slug)}">See all (${items.length})</button>` : ''}
                ${expanded && items.length > 5 && !state.searchQuery.trim() ? `<button type="button" class="ag-see-all" data-collapse-proj="${esc(slug)}">Show less</button>` : ''}
              </div>
            </div>
          `;
        }).join('')
      : `<div class="ag-sb-empty">Chưa tìm thấy cuộc hội thoại nào. Bấm <strong>New Chat</strong> để bắt đầu.</div>`;
  }

  function buildSidebarHtml() {
    const groupsHtml = buildSidebarGroupsHtml();
    const shortHost = hostName.replace(/\.local$/i, '');

    return `
      <aside class="ag-sidebar" aria-label="Conversations sidebar">
        <div class="ag-sb-top">
          <div class="ag-sb-brand">
            <span>Agent Chat</span>
          </div>
          <div class="ag-sb-actions">
            <button type="button" class="ag-icon-btn" id="ag-toggle-search" title="Tìm hội thoại" aria-label="Search conversations">${ICONS.search}</button>
            <button type="button" class="ag-icon-btn" id="ag-collapse-threads" title="Thu gọn danh sách hội thoại" aria-label="Toggle thread sidebar">${ICONS.panel}</button>
          </div>
        </div>
        <div class="ag-new-wrap">
          <button type="button" class="ag-new-btn" id="ag-new-conv-btn">
            ${ICONS.plus}
            <span>New Chat</span>
          </button>
        </div>
        <div class="ag-search-wrap ${state.searchOpen ? '' : 'hidden'}">
          <input id="ag-search-input" class="ag-search-input" type="search" placeholder="Tìm theo tên hoặc project..." value="${esc(state.searchQuery)}" aria-label="Filter conversations">
        </div>
        <div class="ag-sb-section-head">
          <span>${fixedProjectSlug ? esc(fixedProjectSlug) : 'Projects'}</span>
          <button type="button" class="ag-icon-btn" id="ag-refresh-threads" title="Làm mới" aria-label="Refresh threads" style="width:22px;height:22px">${ICONS.refresh}</button>
        </div>
        <div class="ag-sb-scroll" id="ag-sb-groups">${groupsHtml}</div>
        <div class="ag-sb-footer">
          <div class="ag-host-pill" title="Verified CLI adapters: ${verifiedAdapters.map((a) => a.adapter_id).join(', ') || 'none'}">
            <div class="ag-host-left">
              <span class="ag-host-dot"></span>
              <span class="ag-host-name">${esc(shortHost)}</span>
            </div>
            <span class="ag-host-badge">${verifiedAdapters.length} CLI</span>
          </div>
        </div>
      </aside>
    `;
  }

  function renderPhaseBadge(md) {
    const phase = md.phase || '';
    const rnd = Number(md.round || 0);
    if (phase === 'opening') {
      return '<span class="ag-phase-badge proposal">Mở đầu · Vòng 1</span>';
    }
    if (phase === 'debate') {
      return `<span class="ag-phase-badge critique">Vòng ${rnd || 1} · Thảo luận</span>`;
    }
    if (phase === 'clarification') {
      return '<span class="ag-phase-badge clarify">❓ Cần làm rõ nhu cầu</span>';
    }
    if (phase === 'proposal') {
      return `<span class="ag-phase-badge proposal">Vòng ${rnd || 1} · Đề xuất</span>`;
    }
    if (phase === 'critique') {
      const crIdx = rnd > 2 ? ` #${rnd - 1}` : '';
      return `<span class="ag-phase-badge critique">Vòng ${rnd || 2} · Phản biện${crIdx}</span>`;
    }
    if (phase === 'synthesis') {
      return '<span class="ag-phase-badge synthesis">✓ Chốt Kế Hoạch</span>';
    }
    if (phase === 'execution') {
      return `<span class="ag-phase-badge exec">⚡ Thực thi · Vòng ${rnd || 1}</span>`;
    }
    if (phase === 'exec_review') {
      return `<span class="ag-phase-badge review">🔍 Phản biện kiểm tra · Vòng ${rnd || 1}</span>`;
    }
    if (phase === 'exec_report') {
      return md.verified_ok
        ? '<span class="ag-phase-badge report-ok">✅ Nhóm phản biện đã duyệt</span>'
        : '<span class="ag-phase-badge report-warn">⚠️ Báo cáo · Cần kiểm tra</span>';
    }
    return '';
  }

  function renderVerdictBadge(md) {
    const v = String(md.verdict || '').toUpperCase();
    if (v === 'AGREE') {
      return '<span class="ag-verdict-badge agree">✓ Đồng thuận</span>';
    }
    if (v === 'PASS') {
      return '<span class="ag-verdict-badge agree">✓ PASS</span>';
    }
    if (v === 'NEEDS_FIX') {
      return '<span class="ag-verdict-badge revise">↺ Yêu cầu sửa thêm</span>';
    }
    if (v === 'NEED_USER_INPUT') {
      return '<span class="ag-verdict-badge clarify">❓ Cần hỏi bạn</span>';
    }
    if (v === 'REVISE' && md.phase !== 'opening') {
      return '<span class="ag-verdict-badge revise">↻ Đề xuất chỉnh sửa</span>';
    }
    return '';
  }

  function buildMessagesHtml() {
    const msgs = (state.activeDetail && state.activeDetail.messages) || [];

    const classifyTraceBucket = (m) => {
      if (!m) return null;
      const md = (m.metadata && typeof m.metadata === 'object') ? m.metadata : {};
      const tid = String(md.planning_turn_id || '');
      const gtid = String(md.goal_turn_id || '');
      if (m.sender === 'system') {
        if (md.kind === 'planning_start') return { group: 'debate', turnId: tid };
        if (md.kind === 'planning_exec_start' || md.kind === 'planning_exec_retry' || md.kind === 'planning_exec_skipped') {
          return { group: 'exec', turnId: tid };
        }
        if (md.kind === 'goal_start') return { group: 'goal', turnId: gtid };
        return null;
      }
      if (m.sender === 'agent') {
        const ph = String(md.phase || '');
        if (ph === 'opening' || ph === 'debate' || ph === 'proposal' || ph === 'critique') {
          return { group: 'debate', turnId: tid };
        }
        if (ph === 'execution' || ph === 'exec_review') {
          return { group: 'exec', turnId: tid };
        }
        if (ph === 'goal_iter' && !md.is_goal_final) {
          return { group: 'goal', turnId: gtid };
        }
      }
      return null;
    };

    const renderSingleMessage = (m, idx) => {
      const md = (m.metadata && typeof m.metadata === 'object') ? m.metadata : {};
      if (m.sender === 'human') {
        const humanModeTag = md.mode === 'goal'
          ? '🎯 Goal · '
          : (md.mode === 'planning' || md.mode === 'plan_single')
            ? 'Plan · '
            : md.execution_mode === 'review'
              ? 'Review · '
              : md.execution_mode === 'turbo'
                ? '⚡ Turbo · '
                : '';
        return `
          <div class="ag-msg-human">
            <div class="ag-msg-human-bubble">${esc(m.content)}</div>
            <div class="ag-msg-human-meta">${humanModeTag}${esc(formatClock(m.created_at))}</div>
          </div>
        `;
      }
      if (m.sender === 'system') {
        if (md.kind === 'planning_start' && Array.isArray(md.participants) && md.participants.length) {
          const membersHtml = md.participants.map((p) => {
            const rm = roleMeta(p.role);
            const mLbl = p.model || p.adapter_id;
            return `
              <span class="ag-plan-member-chip">
                <span class="ag-role-dot" style="background:${esc(rm.color)}"></span>
                ${renderAdapterBadgeIcon(p.adapter_id)}
                <strong>${esc(p.name)}</strong>
                <span class="mono" style="font-size:10px">${esc(mLbl)}</span>
                ${p.is_lead ? '<span style="color:var(--green);font-weight:600">★</span>' : ''}
              </span>
            `;
          }).join('');
          const modeSummary = md.stop_policy === 'consensus' || md.execution_mode === 'sequential'
            ? `Planning tuần tự · ${md.participants.length} agents · đến khi đồng thuận${md.auto_execute ? ' → ⚡ Tự thực thi & Phản biện lại' : ''}`
            : `Planning · ${md.participants.length} agents · ${Number(md.critique_rounds || 1)} vòng${md.auto_execute ? ' → ⚡ Tự thực thi' : ''}`;
          return `
            <div class="ag-plan-start-banner">
              <div class="ag-plan-start-main">
                <span class="ag-plan-start-label">${ICONS.users}<span>${esc(modeSummary)}</span></span>
                <div class="ag-plan-start-chips">${membersHtml}</div>
              </div>
              <span class="ag-msg-time">${esc(formatClock(m.created_at))}</span>
            </div>
          `;
        }
        if (md.kind === 'planning_exec_start') {
          const ex = md.executor || {};
          const revs = Array.isArray(md.reviewers) ? md.reviewers : [];
          const exModel = ex.model || ex.adapter_id || '';
          const revChips = revs.map((r) => `
            <span class="ag-plan-member-chip">
              <span class="ag-role-dot" style="background:${esc(roleMeta(r.role).color)}"></span>
              <strong>${esc(r.name)}</strong>
            </span>
          `).join('');
          return `
            <div class="ag-plan-start-banner is-exec-start">
              <div class="ag-plan-start-main">
                <span class="ag-plan-start-label is-turbo">⚡ <span>Thực thi kế hoạch (${esc(String(md.permission_mode || 'auto').toUpperCase())})</span></span>
                <div class="ag-plan-start-chips">
                  <span class="ag-plan-member-chip is-exec">
                    ${renderAdapterBadgeIcon(ex.adapter_id)}
                    <strong>⚡ ${esc(ex.name || 'Executor')}</strong>
                    ${exModel ? `<span class="mono" style="font-size:10px">${esc(exModel)}</span>` : ''}
                  </span>
                  ${revChips ? `<span style="font-size:11px;color:var(--ag-text-muted)">→ Phản biện:</span>${revChips}` : ''}
                </div>
              </div>
              <span class="ag-msg-time">${esc(formatClock(m.created_at))}</span>
            </div>
          `;
        }
        if (md.kind === 'planning_exec_retry') {
          return `
            <div class="ag-plan-start-banner is-exec-retry">
              <div class="ag-plan-start-main">
                <span class="ag-plan-start-label is-retry">↺ <span>${esc(m.content)}</span></span>
              </div>
              <span class="ag-msg-time">${esc(formatClock(m.created_at))}</span>
            </div>
          `;
        }
        if (md.kind === 'planning_exec_skipped') {
          return `
            <div class="ag-plan-start-banner is-exec-skipped">
              <div class="ag-plan-start-main">
                <span class="ag-plan-start-label">⏸️ <span>${esc(md.reason || m.content)}</span></span>
              </div>
              <span class="ag-msg-time">${esc(formatClock(m.created_at))}</span>
            </div>
          `;
        }
        if (md.kind === 'resource_drift_playbook' || md.kind === 'resource_apply_playbook') {
          const isDrift = md.kind === 'resource_drift_playbook';
          const pbTitle = md.resource_name
            ? `${isDrift ? (md.kind_label || 'Drift Remediation Playbook') : 'Resource Apply Playbook'}: ${md.resource_name}${md.target_project ? ` → ${md.target_project}` : ''}`
            : (isDrift ? 'Drift Remediation Playbook' : 'Resource Apply Playbook');
          const verBadge = (md.current_version || md.target_version)
            ? `<span class="ag-meta-pill">${esc(md.current_version || '?')} → ${esc(md.target_version || 'latest')}</span>`
            : '';
          const pathLine = md.playbook_path
            ? `<div class="ag-playbook-path">Playbook: <code>${esc(md.playbook_path)}</code></div>`
            : '';
          const hasTurnsInConv = msgs.some((other) => other?.sender === 'human' || other?.sender === 'agent');
          return `
            <details class="ag-playbook-card"${hasTurnsInConv ? '' : ' open'}>
              <summary class="ag-playbook-head">
                <span class="ag-playbook-title">📄 <span>${esc(pbTitle)}</span></span>
                <span class="ag-playbook-meta">
                  ${verBadge}
                  <span class="ag-msg-time">${esc(formatClock(m.created_at))}</span>
                </span>
              </summary>
              <div class="ag-playbook-body">
                ${pathLine}
                <div class="ag-md">${renderMarkdown(m.content || '')}</div>
              </div>
            </details>
          `;
        }
        return `
          <div class="ag-msg-system">
            <span class="ag-msg-system-pill">⇄ ${esc(m.content)}</span>
          </div>
        `;
      }

      const meta = adapterMeta(m.adapter_id);
      const isGoalMsg = md.mode === 'goal' || md.phase === 'goal_iter' || md.phase === 'goal_final';
      const isGoalFinal = Boolean(md.is_goal_final || md.phase === 'goal_final');
      const isSinglePlanMsg = md.mode === 'plan_single' || md.plan_engine === 'single';
      const isPlanMsg = Boolean(md.phase) && !isGoalMsg;
      const isClarify = Boolean(md.needs_user_input || md.phase === 'clarification');
      const isFinalPlan = !isClarify && !md.dry_run && m.sender === 'agent' && Boolean(String(m.content || '').trim())
        && (md.status === undefined || md.status === 'ok')
        && (md.is_final_plan === true || (md.is_final_plan === undefined && md.phase === 'synthesis'));
      const isExecTurn = md.phase === 'execution';
      const isExecReview = md.phase === 'exec_review';
      const isExecReport = Boolean(md.is_exec_report || md.phase === 'exec_report');
      const isPermDenied = md.error_kind === 'permission_denied';
      const isErr = Boolean(md.error || md.error_kind || md.cancelled || md.interrupted || ['error', 'failed', 'cancelled', 'interrupted'].includes(md.status));
      const roleKey = md.agent_role || '';
      const rm = roleMeta(roleKey);
      const durBadge = md.duration_ms > 0 ? `<span class="ag-msg-time">${esc(formatElapsed(md.duration_ms))}</span>` : '';
      const displayName = isPlanMsg ? (md.agent_name || rm.name || meta.label) : meta.label;
      const hasDeniedCmds = isPermDenied && Array.isArray(md.denied_commands) && md.denied_commands.length > 0;
      const readDenied = isPermDenied && !hasDeniedCmds && m.adapter_id === 'agy_local'
        && Array.isArray(md.denied_permissions) && md.denied_permissions.length > 0
        && md.denied_permissions.every((p) => ['read_file', 'view_file', 'list_dir', 'grep_search', 'find_by_name'].includes(p));
      const retryCount = Number(md.permission_retry_count || md.retry_count || 0);
      const canRetry = isPermDenied && !isPlanMsg && !isSinglePlanMsg && !isGoalMsg && idx === msgs.length - 1 && md.execution_mode !== 'turbo' && retryCount < 1;
      const retryRead = canRetry && readDenied && md.execution_mode === 'review';
      const canRetryTurbo = canRetry && !readDenied;
      const deniedReason = String(md.permission_reason || md.error || md.settings_hint || '').trim();
      // Older stored replies recommended Turbo for a read. Keep the failed path and replace that advice.
      const replyBody = readDenied && m.content.includes('Bật Turbo')
        ? m.content.split('- **Cách xử lý:**')[0] + 'Kiểm tra đường dẫn và thử lại trong cùng chế độ.'
        : m.content;
      const mdHtml = renderMarkdown(replyBody);
      const hasWideViz = !workspaceDock && hasWideVisualHtml(mdHtml);
      const execRanForTurn = Boolean(
        isFinalPlan
        && md.planning_turn_id
        && msgs.some((other, oi) => oi > idx
          && (
            (other?.metadata?.planning_turn_id === md.planning_turn_id
              && (other?.metadata?.phase === 'execution' || other?.metadata?.kind === 'planning_exec_start'))
            || (other?.metadata?.mode === 'goal' && other?.metadata?.from_plan_id === String(m.id || ''))
          ))
      );
      const goalIter = Number(md.iteration || 1);
      const goalMax = Number(md.max_iterations || 5);
      const goalOutcome = String(md.goal_outcome || '');
      const goalChangedCnt = Array.isArray(md.changed_files) ? md.changed_files.length : 0;
      const goalBadgeHtml = isGoalMsg
        ? (isGoalFinal
          ? (goalOutcome === 'dry_run'
            ? '<span class="ag-phase-badge clarify">Mô phỏng Goal · Chưa thực thi</span>'
            : goalOutcome === 'achieved'
            ? `<span class="ag-phase-badge report-ok">🎯 Mô hình báo đã đạt Goal · ${goalIter}/${goalMax} vòng</span>`
            : goalOutcome === 'blocked'
              ? `<span class="ag-phase-badge clarify">⏸️ Goal cần xác nhận · ${goalIter}/${goalMax} vòng</span>`
              : goalOutcome === 'cancelled'
                ? `<span class="ag-phase-badge critique">⏹️ Đã dừng Goal · ${goalIter}/${goalMax} vòng</span>`
                : `<span class="ag-phase-badge report-warn">⚠️ Goal · ${goalIter}/${goalMax} vòng</span>`)
          : `<span class="ag-phase-badge exec">🎯 Goal · Vòng ${goalIter}/${goalMax}</span>`)
        : '';
      const cardClasses = [
        'ag-msg-agent',
        hasWideViz ? 'has-viz-wide' : '',
        isPlanMsg ? 'ag-plan-msg' : '',
        isPlanMsg && roleKey ? `ag-plan-role-${roleKey}` : '',
        isFinalPlan && !isErr ? 'ag-plan-final' : '',
        isClarify && !isErr ? 'ag-plan-clarify' : '',
        isExecTurn && !isErr ? 'ag-plan-exec' : '',
        isExecReview && !isErr ? 'ag-plan-exec-review' : '',
        isExecReport && md.verified_ok ? 'ag-plan-report-ok' : '',
        isExecReport && !md.verified_ok ? 'ag-plan-report-warn' : '',
        isGoalFinal && goalOutcome === 'achieved' ? 'ag-goal-achieved' : '',
        isGoalFinal && !['achieved', 'dry_run'].includes(goalOutcome) && !isErr ? 'ag-goal-partial' : '',
        isPermDenied ? 'ag-perm-denied' : (isErr && !isExecReport ? 'ag-plan-error' : ''),
      ].filter(Boolean).join(' ');

      return `
        <article class="${esc(cardClasses)}">
          <div class="ag-msg-agent-head">
            <div class="ag-msg-agent-id">
              ${renderAdapterBadgeIcon(m.adapter_id)}
              <span class="ag-agent-name">${esc(displayName)}</span>
              ${isPlanMsg && rm.label ? `<span style="font-size:11px;color:var(--ag-text-muted)">(${esc(rm.label)})</span>` : ''}
              ${m.model ? `<span class="ag-model-badge">${esc(m.model)}</span>` : (m.adapter_id ? `<span class="mono" style="font-size:10.5px">${esc(m.adapter_id)}</span>` : '')}
              ${md.failover_from ? `<span class="ag-meta-pill" style="border-color:rgba(210,153,34,.45);color:var(--yellow,#d29922)" title="${esc(md.failover_reason || 'Fallback tự động')}">↪ fallback từ ${esc(md.failover_from)}</span>` : ''}
              ${!isPlanMsg && !isGoalMsg && md.context_mode === 'native_resume' ? '<span class="ag-meta-pill accent">Nối phiên CLI</span>' : ''}
              ${isSinglePlanMsg ? '<span class="ag-phase-badge synthesis">Plan (1 model · Review)</span>' : ''}
              ${goalBadgeHtml}
              ${isGoalFinal && goalChangedCnt > 0 ? `<span class="ag-meta-pill">${goalChangedCnt} file sửa</span>` : ''}
              ${!isPlanMsg && !isSinglePlanMsg && md.execution_mode === 'auto' ? '<span class="ag-exec-mode-badge is-auto">Auto</span>' : ''}
              ${!isPlanMsg && !isSinglePlanMsg && md.execution_mode === 'review' ? '<span class="ag-exec-mode-badge is-review">Review</span>' : ''}
              ${!isPlanMsg && !isSinglePlanMsg && md.execution_mode === 'turbo' ? '<span class="ag-exec-mode-badge is-turbo">⚡ Turbo</span>' : ''}
              ${isPermDenied ? `<span class="ag-exec-mode-badge is-perm-denied" title="Chế độ yêu cầu: ${esc(String(md.execution_mode || 'unknown'))}">🔒 Thiếu quyền · ${esc(String(md.execution_mode || 'unknown'))}</span>` : ''}
              ${isPlanMsg ? renderPhaseBadge(md) : ''}
              ${isPlanMsg ? renderVerdictBadge(md) : ''}
              ${m.linked_work_id ? `<span class="ag-meta-pill accent">WI: ${esc(m.linked_work_id)}</span>` : ''}
              ${m.linked_run_id ? `<button type="button" class="ag-ghost-btn" style="height:22px;font-size:11px;padding:0 8px" data-chat-replay="${esc(m.linked_run_id)}">🔎 Replay</button><button type="button" class="ag-ghost-btn" style="height:22px;font-size:11px;padding:0 8px;border-color:rgba(63,185,80,.4);color:var(--green)" data-chat-diff="${esc(m.linked_run_id)}">🔀 Diff</button>` : ''}
              ${durBadge}
              <span class="ag-msg-time">${esc(formatClock(m.created_at))}</span>
            </div>
            <div class="ag-msg-tools">
              <button type="button" class="ag-icon-btn" data-copy-msg="${idx}" title="Copy phản hồi" aria-label="Copy reply" style="width:24px;height:24px">${ICONS.copy}</button>
            </div>
          </div>
          ${renderPersistedToolTrailHtml(md.tool_steps)}
          <div class="ag-md">${mdHtml}</div>${isPermDenied && deniedReason ? `<div class="ag-perm-denied-note">Quyền bị chặn: ${esc(deniedReason)}</div>` : ''}
          ${(retryRead || canRetryTurbo || hasDeniedCmds) ? `
            <div class="ag-plan-final-actions">
              ${retryRead ? `<button type="button" class="ag-ghost-btn" data-perm-retry-mode="${md.execution_mode}" data-perm-retry-idx="${idx}">Thử lại với ${md.execution_mode === 'review' ? 'Review' : 'Auto'}</button>` : ''}
              ${canRetryTurbo ? `<button type="button" class="ag-perm-retry-cta" data-perm-retry-mode="turbo" data-perm-retry-idx="${idx}" title="Tự duyệt lệnh trong phạm vi Factory cho phép, chỉ cho lần thử lại này">⚡ Thử lại với Turbo</button>` : ''}
              ${canRetryTurbo && md.execution_mode === 'review' ? `<button type="button" class="ag-ghost-btn" data-perm-retry-mode="auto" data-perm-retry-idx="${idx}" title="Dùng Auto cho lần thử lại này">Thử lại với Auto</button>` : ''}
              ${hasDeniedCmds ? `<button type="button" class="ag-ghost-btn" data-perm-copy-cmd="${idx}" title="Copy lệnh bị chặn để tự chạy trong Terminal">📋 Copy lệnh</button>` : ''}
            </div>
          ` : ''}
          ${isClarify && !isErr ? `
            <div class="ag-plan-final-actions">
              <button type="button" class="ag-plan-clarify-cta" data-plan-answer="${idx}" title="Trả lời để nhóm Planning tiếp tục phản biện và chốt phương án">💬 Trả lời nhu cầu để tiếp tục chốt Plan</button>
              <button type="button" class="ag-ghost-btn" data-copy-msg="${idx}">📋 Copy</button>
            </div>
          ` : ''}
          ${isFinalPlan && !isErr ? `
            <div class="ag-plan-final-actions">
              ${!execRanForTurn ? `
                <button type="button" class="ag-plan-cta is-goal" data-plan-run-goal="${idx}" title="Triển khai và tự kiểm tra trong giới hạn số vòng của Goal">🎯 Chạy với Goal (${state.selectedMode === 'turbo' ? 'Turbo' : 'Auto'})</button>
                ${!isSinglePlanMsg ? `<button type="button" class="ag-plan-cta is-turbo" data-plan-execute-reviewed="${idx}" title="Triển khai kế hoạch và để phản biện độc lập kiểm tra lại (tối đa 3 vòng sửa)">Triển khai Auto &amp; phản biện</button>` : ''}
              ` : ''}
              <button type="button" class="ag-ghost-btn" data-plan-followup="${idx}" title="Góp ý hoặc chỉnh sửa thêm kế hoạch">${isSinglePlanMsg ? 'Chỉnh sửa Plan' : 'Phản biện thêm'}</button>
              <details class="ag-plan-more" data-plan-more-wrap>
                <summary class="ag-ghost-btn ag-plan-more-btn" title="Thêm tùy chọn" aria-label="More plan actions">⋯</summary>
                <div class="ag-plan-more-menu" role="menu">
                  ${!execRanForTurn ? `
                    <button type="button" class="ag-cpop-item" data-plan-execute-turbo="${idx}">⚡ Triển khai Turbo (không review)</button>
                    <button type="button" class="ag-cpop-item" data-plan-execute="${idx}">Mở bản nháp (Auto)</button>
                  ` : ''}
                  <button type="button" class="ag-cpop-item" data-copy-msg="${idx}">📋 Copy Plan</button>
                </div>
              </details>
            </div>
          ` : ''}
          ${isGoalFinal && !['achieved', 'dry_run'].includes(goalOutcome) && !isErr ? `
            <div class="ag-plan-final-actions">
              <button type="button" class="ag-plan-cta is-goal" data-goal-continue="${idx}" title="Tiếp tục chạy Goal Mode thêm vòng lặp trong cùng cuộc hội thoại">🎯 Tiếp tục Goal (${state.selectedMode === 'turbo' ? 'Turbo' : 'Auto'})</button>
              <button type="button" class="ag-ghost-btn" data-goal-chat="${idx}" title="Thoát Goal Mode và trao đổi bình thường">💬 Chat tiếp</button>
              <button type="button" class="ag-ghost-btn" data-copy-msg="${idx}">📋 Copy</button>
            </div>
          ` : ''}
          ${isExecReport && !md.verified_ok ? `
            <div class="ag-plan-final-actions">
              <button type="button" class="ag-plan-cta" data-exec-continue="${idx}" title="Sửa các điểm phản biện còn lại với Auto trong lượt này">Tiếp tục sửa (Auto)</button>
              <button type="button" class="ag-ghost-btn" data-plan-followup="${idx}" title="Thảo luận lại với nhóm Planning">💬 Thảo luận tiếp</button>
              <button type="button" class="ag-ghost-btn" data-copy-msg="${idx}">📋 Copy Báo cáo</button>
            </div>
          ` : ''}
        </article>
      `;
    };

    const renderTraceGroup = (bucket, items, firstIdx) => {
      if (bucket.group === 'goal') {
        const goalAgentItems = items.filter((it) => it.m.sender === 'agent');
        // If Goal finished in 1 iteration (only system goal_start, 0 prior iterations), don't render an empty trace box!
        if (!goalAgentItems.length) return '';
        const key = `goal:${bucket.turnId || firstIdx}`;
        const isOpen = state.expandedTraces.has(key);
        const totalMs = goalAgentItems.reduce((acc, it) => acc + Math.max(0, Number(it.m.metadata?.duration_ms || 0)), 0);
        const durTxt = totalMs > 0 ? formatElapsed(totalMs) : '';
        const titleText = `🎯 Quá trình chạy Goal · ${goalAgentItems.length} vòng trước`;
        const innerHtml = goalAgentItems.map((it) => renderSingleMessage(it.m, it.idx)).join('');
        return `
          <details class="ag-plan-trace is-goal" data-trace-key="${esc(key)}"${isOpen ? ' open' : ''}>
            <summary class="ag-plan-trace-sum" title="Bấm để xem các vòng lặp Goal trước đó">
              <span class="ag-plan-trace-left">
                <span class="ag-plan-trace-title">${esc(titleText)}</span>
              </span>
              <span class="ag-plan-trace-right">
                ${durTxt ? `<span class="ag-msg-time">${esc(durTxt)}</span>` : ''}
              </span>
            </summary>
            <div class="ag-plan-trace-body">${innerHtml}</div>
          </details>
        `;
      }
      const key = `${bucket.group}:${bucket.turnId || firstIdx}`;
      const isOpen = state.expandedTraces.has(key);
      const startSys = items.find((it) => it.m.sender === 'system' && (it.m.metadata?.kind === 'planning_start' || it.m.metadata?.kind === 'planning_exec_start'));
      const agentItems = items.filter((it) => it.m.sender === 'agent');
      const errCount = agentItems.filter((it) => it.m.metadata?.status === 'error').length;
      const maxRnd = agentItems.reduce((acc, it) => Math.max(acc, Number(it.m.metadata?.round || 0)), 0);
      const totalMs = agentItems.reduce((acc, it) => acc + Math.max(0, Number(it.m.metadata?.duration_ms || 0)), 0);
      const participants = Array.isArray(startSys?.m?.metadata?.participants) ? startSys.m.metadata.participants : [];
      const dotsHtml = participants.length
        ? `<span class="ag-plan-summary-dots">${participants.map((p) => `<span class="ag-role-dot" style="background:${esc(roleMeta(p.role).color)}"></span>`).join('')}</span>`
        : '';
      let titleText = '';
      if (bucket.group === 'debate') {
        const isAutoTeam = startSys?.m?.metadata?.team_mode === 'auto';
        const memberCount = participants.length || new Set(agentItems.map((it) => it.m.metadata?.participant_id || it.m.metadata?.agent_name).filter(Boolean)).size;
        const parts = [
          isAutoTeam ? 'Tự ghép & thảo luận' : 'Thảo luận nhóm',
          memberCount ? `${memberCount} model` : '',
          maxRnd ? `${maxRnd} vòng` : '',
          agentItems.length ? `${agentItems.length} lượt` : 'đang khởi chạy',
        ].filter(Boolean);
        titleText = parts.join(' · ');
      } else {
        const parts = [
          '⚡ Thực thi & phản biện',
          maxRnd ? `${maxRnd} vòng` : '',
          agentItems.length ? `${agentItems.length} lượt` : '',
        ].filter(Boolean);
        titleText = parts.join(' · ');
      }
      const rosterHint = bucket.group === 'debate' && participants.length
        ? participants.map((p) => `${p.name} (${formatShortModelLabel(p.adapter_id, p.model)})`).join(' · ')
        : '';
      const durTxt = totalMs > 0 ? formatElapsed(totalMs) : '';
      const errBadge = errCount > 0 ? `<span class="ag-trace-err-pill">⚠️ ${errCount} lỗi</span>` : '';
      const innerHtml = items.map((it) => renderSingleMessage(it.m, it.idx)).join('');
      return `
        <details class="ag-plan-trace ${bucket.group === 'exec' ? 'is-exec' : ''}" data-trace-key="${esc(key)}"${isOpen ? ' open' : ''}>
          <summary class="ag-plan-trace-sum" title="${esc(rosterHint || 'Bấm để xem chi tiết từng lượt')}">
            <span class="ag-plan-trace-left">
              ${dotsHtml}
              <span class="ag-plan-trace-title">${esc(titleText)}</span>
              ${errBadge}
            </span>
            <span class="ag-plan-trace-right">
              ${rosterHint ? `<span class="ag-plan-trace-roster">${esc(rosterHint)}</span>` : ''}
              ${durTxt ? `<span class="ag-msg-time">${esc(durTxt)}</span>` : ''}
            </span>
          </summary>
          <div class="ag-plan-trace-body">${innerHtml}</div>
        </details>
      `;
    };

    const rendered = [];
    let pendingBucket = null;
    let pendingItems = [];
    let pendingFirstIdx = 0;
    const flushPending = () => {
      if (!pendingItems.length) return;
      rendered.push(renderTraceGroup(pendingBucket, pendingItems, pendingFirstIdx));
      pendingBucket = null;
      pendingItems = [];
    };
    msgs.forEach((m, idx) => {
      const bucket = classifyTraceBucket(m);
      if (bucket) {
        if (pendingBucket && pendingBucket.group === bucket.group && pendingBucket.turnId === bucket.turnId) {
          pendingItems.push({ m, idx });
        } else {
          flushPending();
          pendingBucket = bucket;
          pendingItems = [{ m, idx }];
          pendingFirstIdx = idx;
        }
      } else {
        flushPending();
        rendered.push(renderSingleMessage(m, idx));
      }
    });
    flushPending();

    if (state.isSending) {
      if (state.optimisticHumanText) {
        const optModeTag = state.workflowMode === 'goal'
          ? '🎯 Goal · '
          : state.workflowMode === 'plan'
            ? 'Plan · '
            : state.selectedMode === 'review'
              ? 'Review · '
              : state.selectedMode === 'turbo'
                ? '⚡ Turbo · '
                : '';
        rendered.push(`
          <div class="ag-msg-human">
            <div class="ag-msg-human-bubble">${esc(state.optimisticHumanText)}</div>
            <div class="ag-msg-human-meta">${optModeTag}just now</div>
          </div>
        `);
      }
      const isPlanJob = state.activeJob?.mode === 'planning' || (!state.activeJob && state.workflowMode === 'plan' && normalizePlanEngine(state.planEngine) === 'multi');
      const isGoalJob = state.activeJob?.mode === 'goal' || (!state.activeJob && state.workflowMode === 'goal');
      const elapsedTxt = state.activeJob
        ? `${formatElapsed(state.activeJob.elapsed_ms)}${state.activeJob.steps > 0 ? ` · ${state.activeJob.steps} bước` : ''}`
        : '0s';

      if (isPlanJob) {
        const liveAgents = state.activeJob?.participants_status
          || (state.planningConfig?.participants || []).map((p) => ({ ...p, status: 'queued', stage: 'Khởi tạo...' }));
        const stageTxt = state.activeJob?.stage || 'Đang khởi tạo nhóm Planning...';
        const runningNames = liveAgents.filter((p) => p.status === 'running').map((p) => p.name);
        const stepCnt = state.toolEvents.length || Number(state.activeJob?.steps || 0);
        const detailsSumTxt = runningNames.length
          ? `Chi tiết tiến trình · ${runningNames.join(', ')}${stepCnt ? ` · ${stepCnt} bước` : ''}`
          : `Chi tiết tiến trình${stepCnt ? ` · ${stepCnt} bước` : ''}`;
        rendered.push(`
          <div class="ag-thinking ag-thinking-compact" id="ag-thinking-box" role="status" aria-live="polite" style="margin-left:0">
            <div class="ag-thinking-main">
              <div class="ag-thinking-top">
                <div class="ag-thinking-dots"><span></span><span></span><span></span></div>
                <span id="ag-plan-thinking-title">${planningThinkingTitleHtml(state.activeJob, liveAgents)}</span>
                <span class="ag-thinking-elapsed" id="ag-thinking-elapsed">${esc(elapsedTxt)}</span>
              </div>
              <details class="ag-live-details" id="ag-live-details"${state.liveDetailsOpen ? ' open' : ''}>
                <summary id="ag-live-details-summary">${esc(detailsSumTxt)}</summary>
                <div class="ag-live-details-body">
                  <div class="ag-thinking-stage" id="ag-thinking-stage">${esc(stageTxt)}</div>
                  <div class="ag-plan-live-agents" id="ag-plan-live-agents">${renderPlanningLiveChipsHtml(liveAgents)}</div>
                  <div class="ag-live-tools${state.toolEventsExpanded && state.toolEvents.length > MAX_RECENT_TOOL_EVENTS ? ' is-expanded' : ''}" id="ag-live-tools" style="${state.toolEvents.length ? '' : 'display:none'}">${renderToolEventsHtml(state.toolEvents)}</div>
                </div>
              </details>
            </div>
            ${state.activeJob ? `<button type="button" class="ag-stop-pill" id="ag-stop-inline" ${state.isCancelling ? 'disabled' : ''}>${state.isCancelling ? 'Đang dừng...' : '⏹ Dừng'}</button>` : ''}
          </div>
        `);
      } else {
        const runningAid = state.activeJob?.adapter_id || effectiveAdapterId();
        const runningModelId = state.activeJob?.model || state.selectedModel || '';
        const activeModelLabel = formatShortModelLabel(runningAid, runningModelId);
        const stageTxt = state.activeJob?.stage || 'Đang xử lý...';
        const qn = Number(state.queuedCount || state.activeJob?.queued_count || 0);
        const stepCnt = state.toolEvents.length || Number(state.activeJob?.steps || 0);
        const hasLiveDetails = Boolean(stepCnt || state.streamThoughts);
        const detailsSumTxt = stepCnt
          ? `Xem ${stepCnt} bước xử lý${state.streamThoughts ? ' & suy luận' : ''}`
          : 'Xem suy luận trực tiếp';
        const liveStreamHtml = state.streamText ? renderMarkdown(state.streamText, { isStreaming: true }) : '';
        const thinkingWideCls = !workspaceDock && hasWideVisualHtml(liveStreamHtml) ? 'has-viz-wide' : '';
        const goalIter = Number(state.activeJob?.goal_iteration || 1);
        const goalMax = Number(state.activeJob?.goal_max_iterations || state.goalConfig.maxIterations || 5);
        const runningHeaderHtml = isGoalJob
          ? `<span class="ag-goal-live-icon" aria-hidden="true">${ICONS.target}</span><span id="ag-goal-thinking-title"><strong>Đang chạy Goal</strong> · Vòng ${goalIter}/${goalMax}</span>${activeModelLabel ? `<span class="ag-model-badge">${esc(activeModelLabel)}</span>` : ''}`
          : `${renderAdapterBadgeIcon(runningAid)}<span>Đang xử lý${activeModelLabel ? ` · <strong>${esc(activeModelLabel)}</strong>` : ''}</span>`;
        rendered.push(`
          <div class="ag-thinking ag-thinking-compact ${isGoalJob ? 'is-goal' : ''} ${thinkingWideCls}" id="ag-thinking-box" role="status" aria-live="polite">
            <div class="ag-thinking-main">
              <div class="ag-thinking-top">
                <div class="ag-thinking-dots"><span></span><span></span><span></span></div>
                ${runningHeaderHtml}
                <span class="ag-thinking-elapsed" id="ag-thinking-elapsed">${esc(elapsedTxt)}</span>
                <span class="ag-queued-pill" id="ag-queued-pill" style="${qn > 0 ? '' : 'display:none'}">⏳ Đã xếp hàng: ${qn}</span>
              </div>
              <details class="ag-live-details" id="ag-live-details" style="${hasLiveDetails ? '' : 'display:none'}"${state.liveDetailsOpen ? ' open' : ''}>
                <summary id="ag-live-details-summary">${esc(detailsSumTxt)}</summary>
                <div class="ag-live-details-body">
                  <div class="ag-thinking-stage" id="ag-thinking-stage">${esc(stageTxt)}</div>
                  <div class="ag-live-tools${state.toolEventsExpanded && state.toolEvents.length > MAX_RECENT_TOOL_EVENTS ? ' is-expanded' : ''}" id="ag-live-tools" style="${state.toolEvents.length ? '' : 'display:none'}">${renderToolEventsHtml(state.toolEvents)}</div>
                  <div class="ag-live-thought-body" id="ag-live-thought" style="${state.streamThoughts ? '' : 'display:none'}"><div id="ag-live-thought-body">${esc(state.streamThoughts)}</div></div>
                </div>
              </details>
              <div class="ag-live-stream-bubble" id="ag-live-stream-wrap" style="${state.streamText ? '' : 'display:none'}">
                <div class="ag-md" id="ag-live-stream-md">${liveStreamHtml ? `${liveStreamHtml}<span class="ag-stream-cursor" aria-hidden="true"></span>` : ''}</div>
              </div>
            </div>
            ${state.activeJob ? `<button type="button" class="ag-stop-pill" id="ag-stop-inline" ${state.isCancelling ? 'disabled' : ''}>${state.isCancelling ? 'Đang dừng...' : '⏹ Dừng'}</button>` : ''}
          </div>
        `);
      }
    } else {
      const lastInt = state.activeDetail?.last_interrupted_job;
      let showedInterrupted = false;
      if (lastInt && lastInt.status === 'interrupted') {
        const lastAgentMsg = [...msgs].reverse().find((m) => m.sender === 'agent');
        const intTs = String(lastInt.finished_at || lastInt.started_at || '');
        const agentTs = String(lastAgentMsg?.created_at || '');
        if (!agentTs || (intTs && intTs > agentTs)) {
          showedInterrupted = true;
          rendered.push(`
            <div class="ag-interrupted-banner" role="status">
              <span>⚡ <strong>Phiên xử lý trước bị gián đoạn</strong>: ${esc(lastInt.interrupted_reason || 'Server khởi động lại khi đang xử lý — không tự chạy lại để tránh tác dụng phụ.')}</span>
            </div>
          `);
        }
      }
      if (!showedInterrupted && !state.activeJob) {
        const lastMsg = msgs.length ? msgs[msgs.length - 1] : null;
        const lastKind = lastMsg?.metadata?.kind || '';
        const hasTurns = msgs.some((m) => m?.sender === 'human' || m?.sender === 'agent');
        const hasPlaybook = msgs.some(
          (m) => m?.sender === 'system' && (m?.metadata?.kind === 'resource_drift_playbook' || m?.metadata?.kind === 'resource_apply_playbook')
        );
        if (
          lastMsg?.sender === 'human'
          && (lastKind === 'resource_drift_kickoff' || lastKind === 'resource_apply_kickoff')
          && !msgs.some((m) => m?.sender === 'agent')
        ) {
          const lastIdx = msgs.length - 1;
          rendered.push(`
            <div class="ag-kickoff-banner" role="status">
              <span>⏳ <strong>Yêu cầu chưa được gửi tới agent</strong>: tin nhắn này chỉ mới được lưu vào hội thoại.</span>
              <div class="ag-kickoff-actions">
                <button type="button" class="ag-plan-cta" data-kickoff-run="${lastIdx}">▶ Bắt đầu chạy ngay</button>
                <button type="button" class="ag-ghost-btn" data-kickoff-edit="${lastIdx}">Sửa / chọn agent trước</button>
              </div>
            </div>
          `);
        } else if (!hasTurns && hasPlaybook) {
          rendered.push(`
            <div class="ag-kickoff-ready-hint" role="status">
              ✨ Prompt xử lý đã được điền sẵn bên dưới — kiểm tra lại nhóm agent / chế độ rồi bấm <strong>Enter</strong> để bắt đầu.
            </div>
          `);
        }
      }
    }

    return rendered.join('');
  }

  async function loadAuxContext() {
    if (!state.selectedProject) return;
    state.auxLoading = true;
    const bodyEl = container.querySelector('#ag-aux-body');
    if (bodyEl) bodyEl.innerHTML = '<div style="font-size:12px;color:var(--ag-text-muted);padding:12px">Đang tính ContextCompiler...</div>';
    try {
      const { data } = await apiJson('/api/context/preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          project: state.selectedProject,
          token_budget: 4500,
          pinned_files: Array.from(state.pinnedFiles),
          excluded_files: Array.from(state.excludedFiles),
        }),
      });
      if (data && data.ok) {
        state.auxContextData = data;
      }
    } catch (_) {
      // ignore transient error
    } finally {
      state.auxLoading = false;
      if (!state.disposed && state.auxDrawerOpen) render();
    }
  }

  function buildAuxDrawerHtml() {
    if (!state.auxDrawerOpen) return '';
    const compiled = state.auxContextData?.compiled || null;
    const bench = state.auxContextData?.benchmark || {};
    const refs = Array.isArray(compiled?.injected_context_refs) ? compiled.injected_context_refs : [];
    const fileItems = refs
      .map((r) => (typeof r === 'string' ? r : (r?.path || '')))
      .filter((p) => p && p.includes('/'));
    const uniqueFiles = Array.from(new Set([...state.pinnedFiles, ...fileItems, ...state.excludedFiles]));
    const sessions = (state.activeDetail?.adapter_sessions || []).filter((s) => s.native_session_id && !/^(sess_|plan_)/.test(s.native_session_id));
    const runs = state.activeDetail?.runs || [];
    const wis = state.activeDetail?.work_items || [];

    return `
      <aside class="ag-aux-drawer" id="ag-aux-drawer" aria-label="Context and Activity Drawer">
        <div class="ag-aux-head">
          <span>📐 Context &amp; Activity</span>
          <div style="display:flex;gap:4px">
            <button type="button" class="ag-icon-btn" id="ag-aux-refresh" title="Tính lại ContextCompiler" style="width:24px;height:24px">${ICONS.refresh}</button>
            <button type="button" class="ag-icon-btn" id="ag-aux-close" title="Đóng drawer" style="width:24px;height:24px">${ICONS.close}</button>
          </div>
        </div>
        <div class="ag-aux-body" id="ag-aux-body">
          <div class="ag-aux-section">
            <div class="ag-aux-section-title">
              <span>ContextCompiler</span>
              <span class="mono" style="font-size:10px">${esc(compiled?.compiler_version || 'v3')}</span>
            </div>
            ${state.auxLoading ? '<div style="font-size:11.5px;color:var(--ag-text-muted)">Đang quét...</div>' : `
              <div class="ag-aux-stat-grid">
                <div class="ag-aux-stat">
                  <div class="ag-aux-stat-k">Compiled Est.</div>
                  <div class="ag-aux-stat-v">${esc(bench.compiled_tokens_est ?? compiled?.context_tokens_est ?? '—')} tok</div>
                </div>
                <div class="ag-aux-stat">
                  <div class="ag-aux-stat-k">Saved vs 223K</div>
                  <div class="ag-aux-stat-v" style="color:var(--green)">${bench.reduction_pct != null ? `${bench.reduction_pct}%` : '—'}</div>
                </div>
              </div>
              <div style="font-size:10.5px;color:var(--ag-text-muted);margin-bottom:6px">
                Pin / Exclude files (${state.pinnedFiles.size} pinned · ${state.excludedFiles.size} excluded)
              </div>
              ${uniqueFiles.length ? uniqueFiles.slice(0, 18).map((fp) => {
                const isPinned = state.pinnedFiles.has(fp);
                const isExcl = state.excludedFiles.has(fp);
                return `
                  <div class="ag-aux-file-row">
                    <span class="ag-aux-file-path" data-open-file="${esc(fp)}" title="${esc(fp)}" style="${isExcl ? 'text-decoration:line-through;opacity:.5' : ''}">${esc(fp)}</span>
                    <span style="display:inline-flex;gap:3px;flex-shrink:0">
                      <button type="button" class="ag-mini-act" data-aux-pin="${esc(fp)}" title="${isPinned ? 'Bỏ ghim' : 'Ghim file'}" style="${isPinned ? 'color:var(--green)' : ''}">📌</button>
                      <button type="button" class="ag-mini-act" data-aux-excl="${esc(fp)}" title="${isExcl ? 'Bỏ loại trừ' : 'Loại trừ file'}" style="${isExcl ? 'color:var(--red)' : ''}">⊘</button>
                    </span>
                  </div>
                `;
              }).join('') : '<div style="font-size:11px;color:var(--ag-text-muted)">Chưa có danh sách file — bấm ↻ để tải.</div>'}
            `}
          </div>

          <div class="ag-aux-section">
            <div class="ag-aux-section-title">
              <span>Work Items &amp; Runs</span>
              <span>${wis.length} WI · ${runs.length} runs</span>
            </div>
            ${runs.length ? runs.slice(0, 8).map((r) => `
              <div class="ag-aux-run-row">
                <div style="min-width:0;overflow:hidden">
                  <div class="mono" style="font-size:10.5px;color:var(--ag-text);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(r.id)}</div>
                  <div style="font-size:10px;color:var(--ag-text-muted)">${esc(r.adapter_id || '')} · ${esc(r.execution_status || '')}</div>
                </div>
                <div style="display:flex;gap:4px;flex-shrink:0">
                  <button type="button" class="ag-ghost-btn" style="height:22px;font-size:10.5px;padding:0 6px" data-chat-replay="${esc(r.id)}">🔎</button>
                  <button type="button" class="ag-ghost-btn" style="height:22px;font-size:10.5px;padding:0 6px;color:var(--green)" data-chat-diff="${esc(r.id)}">🔀</button>
                </div>
              </div>
            `).join('') : '<div style="font-size:11px;color:var(--ag-text-muted)">Chưa có Control Plane run nào trong hội thoại này.</div>'}
          </div>

          <div class="ag-aux-section">
            <div class="ag-aux-section-title">
              <span>Session &amp; Memory</span>
              <span>${sessions.length} active</span>
            </div>
            ${sessions.length ? sessions.map((s) => `
              <div class="mono" style="font-size:10.5px;color:var(--ag-text-secondary);padding:3px 0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(s.native_session_id)}">
                ● ${esc(s.adapter_id)}: ${esc((s.native_session_id || '').slice(0, 18))}
              </div>
            `).join('') : '<div style="font-size:11px;color:var(--ag-text-muted);margin-bottom:6px">Chưa có native CLI session.</div>'}
            ${state.activeConvId ? `
              <button type="button" class="ag-ghost-btn" id="ag-aux-compact" style="width:100%;justify-content:center;margin-top:8px">
                🗜️ Compact Context (/compact)
              </button>
            ` : ''}
          </div>
        </div>
      </aside>
    `;
  }

  function buildDashboardOverviewHtml() {
    if (!isUnifiedHome) return '';
    const sum = dashboardSummary || {};
    const ps = sum.projects_summary || {};
    const st = sum.storage || {};
    const vols = st.volumes || {};
    const intV = vols.internal || {};
    const wdV = vols.wd_black || {};
    const gs = (st.guard && st.guard.summary) || {};
    const cpi = sum.control_plane || {};
    const toolsSum = sum.tools_summary || {};

    const realProjs = projectList.filter((p) => p.name !== FACTORY_PROJECT_SLUG);
    const totalProjs = ps.total ?? realProjs.length;
    const activeProjs = ps.active_projects || realProjs.filter((p) => p.status === 'active');
    const activeCount = ps.active ?? activeProjs.length;
    const pausedCount = ps.paused ?? realProjs.filter((p) => p.status === 'paused').length;
    const archivedCount = ps.archived ?? realProjs.filter((p) => p.status === 'archived').length;
    const healthyCount = ps.healthy ?? activeProjs.filter((p) => p.health_status === 'healthy').length;
    const warnCount = (ps.warning ?? activeProjs.filter((p) => p.health_status === 'warning').length)
      + (ps.critical ?? activeProjs.filter((p) => p.health_status === 'critical').length);
    const avgHealth = ps.avg_health_score;

    const leaksCount = Number(gs.leaks_count || 0);
    const guardPassed = Number(gs.passed || 0);
    const guardTotal = Number(gs.total || 0);
    const storageOk = leaksCount === 0 && wdV.mounted !== false;
    const intColor = healthColor(intV.status);
    const wdColor = wdV.mounted === false ? 'var(--red)' : (wdV.status === 'critical' ? 'var(--red)' : wdV.status === 'warning' ? 'var(--yellow)' : 'var(--accent)');

    const openFindingsCount = Number(cpi.open_findings_count || 0);
    const openFindings = Array.isArray(cpi.open_findings) ? cpi.open_findings : [];
    const recentRuns = Array.isArray(cpi.recent_runs) ? cpi.recent_runs : [];
    const activeRuns = Number(cpi.active_runs || 0);
    const totalRuns = Number(cpi.all_runs_count || 0);
    const totalTok = Number(cpi.all_runs_tokens || 0);
    const sbVerified = Boolean(cpi.sandbox_verified);
    const ramPressure = cpi.ram_pressure_level || 'normal';
    const isUnlimited = Boolean(
      cpi.unlimited_concurrency || cpi.admitted_concurrency == null || Number(cpi.admitted_concurrency) < 0
    );
    const slots = isUnlimited ? null : Number(cpi.admitted_concurrency);
    const hasBgQuota = cpi.admitted_background_concurrency != null;
    const bgCap = hasBgQuota ? Number(cpi.admitted_background_concurrency) : null;
    const bgActive = Number(cpi.active_background_slots || 0);
    const interActive = Number(cpi.active_interactive_slots || 0);
    const pendingBg = Number(cpi.pending_background_runs || 0);
    const govReasons = Array.isArray(cpi.governor_reasons) ? cpi.governor_reasons : [];
    const minRamGb = (Number(cpi.min_available_ram_mb || 4096) / 1024).toFixed(0);
    const swapMb = cpi.swap_used_mb;
    const cpuLoad = cpi.cpu_load_1m;
    const adaptersList = Array.isArray(cpi.verified_adapters) ? cpi.verified_adapters : [];

    const factoryProj = projectMap.get(FACTORY_PROJECT_SLUG) || sum.factory || {};
    const selectedSubProj = state.selectedProject !== FACTORY_PROJECT_SLUG ? projectMap.get(state.selectedProject) : null;
    const extraSelectedVisible = selectedSubProj && !activeProjs.some((p) => p.name === selectedSubProj.name);
    const boardProjects = (extraSelectedVisible ? [...activeProjs, selectedSubProj] : activeProjs)
      .slice()
      .sort((a, b) => {
        const pa = isPinnedProject(a.name) ? 0 : 1;
        const pb = isPinnedProject(b.name) ? 0 : 1;
        if (pa !== pb) return pa - pb;
        if (pa === 0) {
          const oa = pinnedOrderOf(a.name);
          const ob = pinnedOrderOf(b.name);
          if (oa !== ob) return oa - ob;
        }
        return String(a.name).localeCompare(String(b.name));
      });

    const renderProjectRow = (p) => {
      const isSelected = state.selectedProject === p.name;
      const isPinned = Boolean(p.pinned) || isPinnedProject(p.name);
      const displayName = p.display_name || projectDisplayName(p.name);
      const dotClr = healthColor(p.health_status);
      const score = p.health_score;
      const scoreCls = p.health_status === 'critical' ? 'is-err' : (p.health_status === 'warning' ? 'is-warn' : 'is-ok');
      const dirtyNum = Number(p.git_dirty || 0);
      const featCnt = Number(p.feature_count ?? (p.feature_map && p.feature_map.total_features) ?? 0);
      const topIssue = (Array.isArray(p.top_issues) && p.top_issues[0]) || '';
      const rowTip = [
        p.description || '',
        `${p.git_branch || 'no-git'} · ${featCnt} features`,
        p.last_commit_date ? `commit ${p.last_commit_date}` : '',
        topIssue,
      ].filter(Boolean).join(' · ');

      return `
        <div class="ag-dash-proj-row ${isPinned ? 'is-pinned' : ''} ${isSelected ? 'is-active' : ''}">
          <button
            type="button"
            class="ag-dash-proj-row-main"
            data-dash-select-proj="${esc(p.name)}"
            aria-pressed="${isSelected ? 'true' : 'false'}"
            title="${esc(rowTip || `Chọn ${displayName} để hỏi AI trực tiếp`)}"
          >
            <div class="ag-dash-proj-ident">
              ${isPinned
                ? `<span class="ag-dash-pin-ic" aria-hidden="true">${ICONS.pin}</span>`
                : `<span class="ag-dash-health-dot" style="background:${dotClr}" aria-hidden="true"></span>`}
              <span class="ag-dash-proj-title">${esc(displayName)}</span>
              ${isPinned ? '<span class="ag-pin-tag">PIN</span>' : ''}
              ${isSelected ? '<span class="ag-dash-selected-tag">Chat</span>' : ''}
              ${p.git_branch ? `<span class="ag-dash-proj-branch">${esc(p.git_branch)}</span>` : ''}
            </div>
            <div class="ag-dash-proj-badges">
              ${score != null ? `<span class="ag-dash-pill-tag ${scoreCls}">${esc(score)}/100</span>` : ''}
              ${dirtyNum > 0 ? `<span class="ag-dash-pill-tag is-warn" title="${esc(dirtyNum)} uncommitted changes">${esc(dirtyNum)} dirty</span>` : ''}
              ${p.doc_stale ? '<span class="ag-dash-pill-tag is-warn">stale</span>' : ''}
            </div>
          </button>
          <div class="ag-dash-proj-row-acts">
            <button
              type="button"
              class="ag-dash-mini-btn"
              data-dash-open-proj="${esc(p.name)}"
              title="Mở Project Dashboard của ${esc(displayName)}"
              aria-label="Open ${esc(displayName)} overview"
            >${ICONS.external}</button>
            <button
              type="button"
              class="ag-dash-mini-btn"
              data-dash-open-ide="${esc(p.name)}"
              title="Mở ${esc(displayName)} trong VS Code Workspace"
              aria-label="Open ${esc(displayName)} IDE"
            >IDE</button>
          </div>
        </div>
      `;
    };

    const runStatusColor = (stVal) => {
      if (stVal === 'succeeded' || stVal === 'passed' || stVal === 'done') return 'var(--green)';
      if (stVal === 'running' || stVal === 'starting' || stVal === 'claimed') return 'var(--accent)';
      if (stVal === 'failed' || stVal === 'timed_out' || stVal === 'blocked') return 'var(--red)';
      return 'var(--yellow)';
    };

    const sevRank = (s) => {
      const k = String(s || '').toLowerCase();
      if (k === 'critical') return 0;
      if (k === 'high') return 1;
      if (k === 'medium') return 2;
      return 3;
    };
    const sevShort = (s) => {
      const k = String(s || 'medium').toLowerCase();
      if (k === 'critical') return 'crit';
      if (k === 'medium') return 'med';
      return k;
    };
    const sortedFindings = openFindings.slice().sort((a, b) => {
      const d = sevRank(a.severity) - sevRank(b.severity);
      if (d !== 0) return d;
      return Number(b.occurrence_count || 1) - Number(a.occurrence_count || 1);
    });
    const liveRuns = Array.isArray(cpi.live_runs)
      ? cpi.live_runs
      : recentRuns.filter((r) => ['running', 'starting', 'claimed', 'queued'].includes(String(r.execution_status || '').toLowerCase()));
    const maxFindingRows = liveRuns.length > 0 ? Math.max(1, 3 - Math.min(2, liveRuns.length)) : 3;
    const visibleFindings = sortedFindings.slice(0, maxFindingRows);
    const hiddenFindingsCount = Math.max(0, openFindingsCount - visibleFindings.length);

    const liveRunsHtml = liveRuns.slice(0, 2).map((r) => {
      const clickAttr = r.conversation_id
        ? `data-dash-open-conv="${esc(r.conversation_id)}"`
        : (r.source === 'cp_run' ? `data-chat-replay="${esc(r.id)}"` : 'data-dash-nav="control-plane"');
      const subText = [
        r.kind === 'planning' ? 'Planning' : (r.kind === 'chat_qa' ? 'Chat' : (r.execution_profile || 'run')),
        r.adapter_id || '',
        r.stage || r.prompt_preview || '',
      ].filter(Boolean).join(' · ');
      const pillTxt = r.execution_status === 'queued' ? 'chờ chạy' : (r.execution_status === 'cancelling' ? 'đang dừng' : 'đang chạy');
      return `
        <button type="button" class="ag-dash-run-row" ${clickAttr} title="Đang chạy — ${esc(r.stage || r.prompt_preview || r.id)}">
          <span class="ag-dash-health-dot" style="background:var(--green)" aria-hidden="true"></span>
          <span class="ag-dash-run-main">
            <strong>${esc(projectDisplayName(r.project_slug) || r.project_name || 'factory')}</strong>
            <span class="ag-dash-run-sub">${esc(subText)}</span>
          </span>
          <span class="ag-dash-pill-tag is-accent">${esc(pillTxt)}</span>
        </button>
      `;
    }).join('');

    const findingsHtml = visibleFindings.length
      ? visibleFindings.map((f) => {
          const sev = String(f.severity || 'medium').toLowerCase();
          const sevCls = (sev === 'critical' || sev === 'high') ? 'is-err' : (sev === 'medium' ? 'is-warn' : 'is-neutral');
          const featTxt = f.feature_id ? ` · ${f.feature_id}` : '';
          const askPrompt = `Phân tích finding [${sev}] "${f.category}"${f.feature_id ? ` ở feature ${f.feature_id}` : ''} của project ${f.project_slug || 'factory'}${f.evidence_preview ? ` (${f.evidence_preview})` : ''} và đề xuất cách khắc phục.`;
          const rowTitle = `${f.project_slug || 'factory'} · ${f.category || 'finding'}${featTxt}${f.evidence_preview ? `\n${f.evidence_preview}` : ''}`;
          return `
            <div class="ag-dash-finding-row" title="${esc(rowTitle)}">
              <div class="ag-dash-finding-head">
                <span class="ag-dash-pill-tag ${sevCls}">${esc(sevShort(sev))}</span>
                <span class="ag-dash-finding-proj">${esc(f.project_slug || 'factory')}</span>
                <span class="ag-dash-finding-cat">${esc(f.category || 'finding')}${esc(featTxt)}</span>
                ${Number(f.occurrence_count || 1) > 1 ? `<span class="mono ag-dash-muted-xs">×${esc(f.occurrence_count)}</span>` : ''}
              </div>
              <button
                type="button"
                class="ag-dash-ask-chip"
                data-dash-ask-project="${esc(f.project_slug || FACTORY_PROJECT_SLUG)}"
                data-dash-ask-prompt="${esc(askPrompt)}"
                title="Hỏi AI phân tích finding này"
              >Hỏi AI</button>
            </div>
          `;
        }).join('')
      : (liveRuns.length ? '' : `
          <div class="ag-dash-clean-row"><span class="ag-dash-health-dot" style="background:var(--green)"></span><span>Hệ thống ổn định — 0 open findings</span></div>
          ${recentRuns.slice(0, 2).map((r) => {
            const durTxt = r.duration_ms != null ? `${(Number(r.duration_ms) / 1000).toFixed(1)}s` : '—';
            return `
              <button type="button" class="ag-dash-run-row" data-chat-replay="${esc(r.id)}" title="Xem Replay của run ${esc(r.id)}">
                <span class="ag-dash-health-dot" style="background:${runStatusColor(r.execution_status)}" aria-hidden="true"></span>
                <span class="ag-dash-run-main">
                  <strong>${esc(projectDisplayName(r.project_slug) || 'factory')}</strong>
                  <span class="ag-dash-run-sub">${esc(r.execution_profile || 'run')}</span>
                </span>
                <span class="ag-dash-run-meta mono">${esc(durTxt)} · ${esc(formatRelativeTime(r.created_at))}</span>
              </button>
            `;
          }).join('')}
        `);

    const analyzeAllPrompt = openFindingsCount > 0
      ? `Phân tích ${openFindingsCount} open findings và trạng thái hiện tại của toàn bộ SoftwareFactory (${activeCount} active projects, Storage Guard, Control Plane) rồi đề xuất thứ tự xử lý ưu tiên.`
      : 'Đánh giá nhanh tình trạng tổng thể của SoftwareFactory, các project đang active, Storage Guard và đề xuất đầu việc ưu tiên tiếp theo.';

    const projCardTitle = `Projects: ${activeCount} active, ${pausedCount} paused, ${archivedCount} archived${avgHealth != null ? ` · avg ${avgHealth}/100` : ''}`;
    const storageCardTitle = `Storage Guard: ${leaksCount} leaks${guardTotal ? ` (${guardPassed}/${guardTotal} checks)` : ''} · Internal SSD ${fmtGbOrTb(intV.avail_gb)} / ${fmtGbOrTb(intV.total_gb)} · WD_BLACK ${fmtGbOrTb(wdV.avail_gb)} / ${fmtGbOrTb(wdV.total_gb)}`;
    const slotLabel = ramPressure === 'critical' || (!isUnlimited && slots <= 0)
      ? `Tạm dừng thêm (RAM ≤ ${minRamGb} GB)`
      : (hasBgQuota
          ? `BG ${bgActive}/${bgCap} · Chat ${isUnlimited ? '∞' : slots}${interActive > 0 ? ` (${interActive})` : ''}${pendingBg > 0 ? ` · Queue ${pendingBg}` : ''}`
          : (isUnlimited ? `Không giới hạn (RAM > ${minRamGb} GB)` : `${slots} slots`));
    const hostCardTitle = `Host RAM: ${cpi.ok ? fmtRamGb(cpi.ram_available_mb) : '—'} free · ${ramPressure} · ${slotLabel}${govReasons.length ? ` · ${govReasons.join('; ')}` : ''} · Swap ${swapMb != null ? `${swapMb} MB` : '—'}${cpuLoad != null ? ` · Load ${cpuLoad}` : ''}`;
    const cpCardTitle = `Control Plane: ${openFindingsCount} open findings · ${totalRuns} runs (${fmtTokShort(totalTok)} tok) · CLI: ${adaptersList.join(', ') || 'none'}${toolsSum.total > 0 ? ` · ${toolsSum.connected}/${toolsSum.total} MCP` : ''}`;
    const footMetaParts = [
      hiddenFindingsCount > 0 ? `+${hiddenFindingsCount} finding khác` : '',
    ].filter(Boolean).join(' · ');

    return `
      <div class="ag-dash-deck" aria-label="Factory Dashboard Overview">
        <!-- Band 1: Compact Essential Telemetry Strip -->
        <div class="ag-dash-metrics">
          <button type="button" class="ag-dash-card" data-dash-nav="projects" title="${esc(projCardTitle)}">
            <div class="ag-dash-card-head">
              <span class="ag-dash-card-k">Projects</span>
              <span class="ag-dash-pill-tag is-ok">${esc(activeCount)} active</span>
            </div>
            <div class="ag-dash-card-val">
              <span>${esc(totalProjs)}</span>
              ${avgHealth != null ? `<span class="ag-dash-val-unit">avg ${esc(avgHealth)}/100</span>` : ''}
            </div>
            <div class="ag-dash-card-sub">
              ${warnCount > 0
                ? `<span style="color:var(--yellow);font-weight:600">${esc(warnCount)} warn</span>${healthyCount > 0 ? `<span class="ag-dash-sub-sep">·</span><span>${esc(healthyCount)} healthy</span>` : ''}`
                : `<span style="color:var(--green)">${esc(healthyCount || activeCount)} healthy</span>`}
            </div>
          </button>

          <button type="button" class="ag-dash-card" data-dash-nav="storage" title="${esc(storageCardTitle)}">
            <div class="ag-dash-card-head">
              <span class="ag-dash-card-k">Storage Guard</span>
              <span class="ag-dash-pill-tag ${storageOk ? 'is-ok' : 'is-err'}">${wdV.mounted === false ? 'Unmounted' : (leaksCount > 0 ? `${leaksCount} leak` : '0 leaks')}</span>
            </div>
            <div class="ag-dash-bars">
              <div class="ag-dash-bar-inline">
                <span class="ag-dash-bar-lbl">SSD</span>
                <div class="ag-dash-bar-track"><div class="ag-dash-bar-fill" style="width:${Math.min(100, Number(intV.used_pct || 0))}%;background:${intColor}"></div></div>
                <strong class="ag-dash-bar-val" style="color:${intColor}">${esc(fmtGbOrTb(intV.avail_gb))}</strong>
              </div>
              <div class="ag-dash-bar-inline">
                <span class="ag-dash-bar-lbl">WD_BLACK</span>
                <div class="ag-dash-bar-track"><div class="ag-dash-bar-fill" style="width:${Math.min(100, Number(wdV.used_pct || 0))}%;background:${wdColor}"></div></div>
                <strong class="ag-dash-bar-val" style="color:${wdColor}">${esc(fmtGbOrTb(wdV.avail_gb))}</strong>
              </div>
            </div>
          </button>

          <button type="button" class="ag-dash-card" data-dash-nav="control-plane" title="${esc(hostCardTitle)}">
            <div class="ag-dash-card-head">
              <span class="ag-dash-card-k">Host RAM</span>
              <span class="ag-dash-pill-tag ${ramPressure === 'normal' ? 'is-ok' : (ramPressure === 'critical' ? 'is-err' : 'is-warn')}">${esc(ramPressure)}</span>
            </div>
            <div class="ag-dash-card-val">
              <span>${cpi.ok ? esc(fmtRamGb(cpi.ram_available_mb)) : '—'}</span>
              <span class="ag-dash-val-unit">free</span>
            </div>
            <div class="ag-dash-card-sub">
              ${hasBgQuota
                ? `<span class="mono" style="font-size:11px">BG ${esc(bgActive)}/${esc(bgCap)} · Chat ${isUnlimited ? '∞' : esc(slots)}</span><span class="ag-dash-sub-sep">·</span>`
                : ''}
              <span style="color:${sbVerified ? 'var(--green)' : 'var(--yellow)'};font-weight:600">${sbVerified ? 'Sandbox OK' : 'Sandbox Unverified'}</span>
            </div>
          </button>

          <button type="button" class="ag-dash-card" data-dash-nav="control-plane" title="${esc(cpCardTitle)}">
            <div class="ag-dash-card-head">
              <span class="ag-dash-card-k">AI &amp; Control</span>
              <span class="ag-dash-pill-tag ${activeRuns > 0 ? 'is-accent' : (openFindingsCount > 0 ? 'is-warn' : 'is-ok')}">${activeRuns > 0 ? `${esc(activeRuns)} running` : `${esc(openFindingsCount)} findings`}</span>
            </div>
            <div class="ag-dash-card-val">
              <span>${esc(activeRuns > 0 ? activeRuns : verifiedAdapters.length)}</span>
              <span class="ag-dash-val-unit">${activeRuns > 0 ? 'active runs' : 'CLI ready'}</span>
            </div>
            <div class="ag-dash-card-sub">
              ${toolsSum.total > 0 ? `<span>${esc(toolsSum.connected)}/${esc(toolsSum.total)} MCP</span><span class="ag-dash-sub-sep">·</span>` : ''}
              <span>${esc(totalRuns)} runs</span>
            </div>
          </button>
        </div>

        <!-- Band 2: Compact 2-Column Essential Board -->
        <div class="ag-dash-board">
          <section class="ag-dash-panel" aria-label="Pinned and Active Projects">
            <div class="ag-dash-panel-head">
              <div class="ag-dash-panel-title-wrap">
                <h2 class="ag-dash-panel-title">Active Projects</h2>
                <span class="ag-dash-panel-hint">Chọn để chat</span>
              </div>
              <button type="button" class="ag-dash-link-btn" data-dash-nav="projects">Tất cả (${esc(totalProjs)}) →</button>
            </div>
            <div class="ag-dash-proj-list">
              <div class="ag-dash-proj-row is-pinned ${state.selectedProject === FACTORY_PROJECT_SLUG ? 'is-active' : ''}">
                <button
                  type="button"
                  class="ag-dash-proj-row-main"
                  data-dash-select-proj="${FACTORY_PROJECT_SLUG}"
                  aria-pressed="${state.selectedProject === FACTORY_PROJECT_SLUG ? 'true' : 'false'}"
                  title="Factory Root — quản trị toàn bộ ${esc(totalProjs)} projects, Storage Guard &amp; Control Plane"
                >
                  <div class="ag-dash-proj-ident">
                    <span class="ag-dash-pin-ic" aria-hidden="true">${ICONS.pin}</span>
                    <span class="ag-dash-proj-title">SoftwareFactory</span>
                    <span class="ag-pin-tag">PIN</span>
                    ${state.selectedProject === FACTORY_PROJECT_SLUG ? '<span class="ag-dash-selected-tag">Chat</span>' : ''}
                    <span class="ag-dash-proj-branch">${esc(factoryProj.git_branch || 'main')}</span>
                  </div>
                  <div class="ag-dash-proj-badges">
                    ${Number(factoryProj.git_dirty || 0) > 0 ? `<span class="ag-dash-pill-tag is-warn">${esc(factoryProj.git_dirty)} dirty</span>` : ''}
                  </div>
                </button>
                <div class="ag-dash-proj-row-acts">
                  <button type="button" class="ag-dash-mini-btn" data-dash-nav="health" title="Mở Factory Health Check" aria-label="Open Factory Health Check">Health</button>
                </div>
              </div>
              ${boardProjects.map(renderProjectRow).join('') || '<div class="ag-dash-empty-sub">Chưa có project nào đang active.</div>'}
            </div>
          </section>

          <section class="ag-dash-panel" aria-label="Open Findings and Attention">
            <div class="ag-dash-panel-head">
              <div class="ag-dash-panel-title-wrap">
                <h2 class="ag-dash-panel-title">Cần chú ý</h2>
                <span class="ag-dash-panel-hint">${esc(openFindingsCount)} open</span>
              </div>
              <div class="ag-dash-panel-actions">
                ${!sbVerified ? '<button type="button" class="ag-dash-foot-btn" id="ag-dash-verify-sb" title="Kiểm tra ExecutionSandbox AC-26">Verify</button>' : ''}
                <button type="button" class="ag-dash-link-btn" data-starter="${esc(analyzeAllPrompt)}">Phân tích →</button>
              </div>
            </div>
            <div class="ag-dash-activity-body">
              ${liveRunsHtml}
              ${findingsHtml}
            </div>
            <div class="ag-dash-panel-foot">
              <span>${esc(footMetaParts || 'Control Plane')}</span>
              <button type="button" class="ag-dash-link-btn is-subtle" data-dash-nav="control-plane">Control Plane →</button>
            </div>
          </section>
        </div>
      </div>
    `;
  }

  function dockEmblemForAdapter(adapterId) {
    if (adapterId === 'codex_local') return ICONS.codexMark;
    if (adapterId === 'claude_local') return ICONS.claudeMark;
    if (adapterId === 'gemini_local') return ICONS.geminiMark;
    return ICONS.codexMark;
  }

  function notifyDockHost() {
    if (!workspaceDock || typeof onAdaptersReady !== 'function') return;
    const effAid = effectiveAdapterId();
    const meta = adapterMeta(effAid);
    const adapters = verifiedAdapters.map((a) => {
      const m = adapterMeta(a.adapter_id);
      return {
        id: a.adapter_id,
        label: m.tabLabel || m.label,
        fullLabel: m.label,
        short: m.short,
      };
    });
    try {
      onAdaptersReady({
        adapters,
        activeAdapterId: effAid,
        activeAdapterLabel: meta.tabLabel || meta.label,
        activeModel: state.selectedModel || getAdapterModelsInfo(effAid).cliDefault || '',
        mode: composerPermission(),
      });
    } catch (_) {}
  }

  function buildDockHeaderHtml(isEmptyCanvas, conv) {
    const titleLabel = !isEmptyCanvas && conv ? (conv.title || conv.id) : 'Chats';
    return `
      <div class="ag-dock-head">
        <div class="ag-dock-head-left">
          ${!isEmptyCanvas ? `
            <button type="button" class="ag-dock-back-btn" id="ag-dock-back" title="Quay lại danh sách Chats">
              ${ICONS.arrowLeft}
              <span>Chats</span>
            </button>
            <span class="ag-dock-head-sep" aria-hidden="true">/</span>
            <span class="ag-dock-head-title" title="${esc(titleLabel)}">${esc(titleLabel)}</span>
          ` : `<span class="ag-dock-head-label">Chats</span>`}
        </div>
        <div class="ag-dock-head-actions">
          <button type="button" class="ag-dock-icon-btn ${state.dockViewAll ? 'active' : ''}" id="ag-dock-history" title="Lịch sử hội thoại (${state.conversations.length})" aria-label="Chat history">${ICONS.historyClock}</button>
          <button type="button" class="ag-dock-icon-btn ${state.dockPopover === 'model' ? 'active' : ''}" id="ag-dock-settings" title="Model &amp; cài đặt CLI" aria-label="CLI settings">${ICONS.settingsGear}</button>
          <button type="button" class="ag-dock-icon-btn" id="ag-dock-new" title="Hội thoại mới" aria-label="New chat">${ICONS.composeBox}</button>
        </div>
      </div>
    `;
  }

  function buildDockRecentsHtml() {
    const allConvs = state.conversations || [];
    const q = state.dockSearch.trim().toLowerCase();
    const filtered = q
      ? allConvs.filter((c) => String(c.title || c.id || '').toLowerCase().includes(q))
      : allConvs;
    const visible = state.dockViewAll ? filtered.slice(0, 60) : filtered.slice(0, 3);
    const total = allConvs.length;

    return `
      <div class="ag-dock-recents ${state.dockViewAll ? 'is-expanded' : ''}">
        ${state.dockViewAll ? `
          <div class="ag-dock-search-wrap">
            <input type="text" class="ag-dock-search-input" id="ag-dock-search" value="${esc(state.dockSearch)}" placeholder="Tìm cuộc hội thoại..." aria-label="Search chats">
          </div>
        ` : ''}
        <div class="ag-dock-chat-list">
          ${visible.length ? visible.map((c) => {
            const isActive = c.id === state.activeConvId;
            const isRunning = state.runningJobsByConv.has(c.id) || (isActive && Boolean(state.activeJob));
            const isUnreadDone = !isRunning && isConvUnreadCompleted(c);
            return `
              <div class="ag-dock-chat-row ${isActive ? 'active' : ''} ${isUnreadDone ? 'has-unread' : ''}">
                <button type="button" class="ag-dock-chat-btn" data-dock-conv="${esc(c.id)}" title="${esc(c.title || c.id)}">
                  ${isRunning ? '<span class="ag-thread-running-dot" aria-label="Running"></span>' : ''}
                  <span class="ag-dock-chat-title">${esc(c.title || 'Cuộc hội thoại mới')}</span>
                  ${isUnreadDone ? `<span class="ag-thread-unread-check" title="Đã hoàn thành — bấm để xem" aria-label="Completed unread">${ICONS.check}</span>` : ''}
                  <span class="ag-dock-chat-time">${esc(formatRelativeTime(c.updated_at || c.created_at))}</span>
                </button>
                <div class="ag-dock-chat-actions">
                  <button type="button" class="ag-mini-act" data-rename-conv="${esc(c.id)}" title="Đổi tên" aria-label="Rename">${ICONS.edit}</button>
                  <button type="button" class="ag-mini-act" data-archive-conv="${esc(c.id)}" title="Lưu trữ" aria-label="Archive">${ICONS.archive}</button>
                </div>
              </div>
            `;
          }).join('') : `
            <div class="ag-dock-empty-chats">${q ? 'Không tìm thấy hội thoại phù hợp.' : `Chưa có hội thoại nào trong ${esc(state.selectedProject || 'project')}.`}</div>
          `}
        </div>
        ${total > 3 ? `
          <button type="button" class="ag-dock-view-all" id="ag-dock-view-all">
            ${state.dockViewAll ? 'Show less' : `View all (${total})`}
          </button>
        ` : ''}
      </div>
    `;
  }

  function buildDockPopoverHtml() {
    const pop = state.dockPopover;
    if (!pop) return '';
    const effAid = effectiveAdapterId();
    const mInfo = getAdapterModelsInfo(effAid);
    const activeFile = typeof getActiveFile === 'function' ? getActiveFile() : '';

    if (pop === 'plus') {
      return `
        <div class="ag-dock-popover" id="ag-dock-popover" role="menu">
          <button type="button" class="ag-dock-pop-item" id="ag-pop-attach">
            ${ICONS.paperclip}<span>Đính kèm file / ảnh...</span>
          </button>
          ${activeFile ? `
            <button type="button" class="ag-dock-pop-item" id="ag-pop-mention-file">
              ${ICONS.folder}<span>Đính kèm @${esc(activeFile.split('/').pop())}</span>
            </button>
          ` : ''}
          <button type="button" class="ag-dock-pop-item ${state.workflowMode === 'plan' ? 'is-selected' : ''}" id="ag-pop-planning">
            ${ICONS.planDoc}<span>${state.workflowMode === 'plan' ? 'Tắt Plan Mode' : 'Bật Plan Mode (/plan)'}</span>
          </button>
          <button type="button" class="ag-dock-pop-item ${state.workflowMode === 'goal' ? 'is-selected' : ''}" id="ag-pop-goal">
            ${ICONS.target}<span>${state.workflowMode === 'goal' ? 'Tắt Goal Mode' : 'Bật Goal Mode (/goal)'}</span>
          </button>
          ${state.activeConvId ? `
            <button type="button" class="ag-dock-pop-item" id="ag-pop-compact">
              ${ICONS.layers}<span>Nén ngữ cảnh (/compact)</span>
            </button>
          ` : ''}
        </div>
      `;
    }

    if (pop === 'mode') {
      const curMode = composerPermission();
      return `
        <div class="ag-dock-popover" id="ag-dock-popover" role="menu">
          <div class="ag-dock-pop-head">Chế độ thực thi</div>
          ${CHAT_MODE_ORDER.map((mid) => {
            const m = CHAT_MODES[mid];
            return `
              <button type="button" class="ag-dock-pop-item ${curMode === m.id ? 'is-selected' : ''}" data-dock-mode="${m.id}">
                <span class="ag-dock-pop-check">${curMode === m.id ? '✓' : ''}</span>
                <span class="ag-dock-pop-icon ${esc(m.cssClass)}">${chatModeIcon(m.id)}</span>
                <span class="ag-dock-pop-col">
                  <strong>${esc(m.label)}</strong>
                  <small>${esc(m.desc)}</small>
                </span>
              </button>
            `;
          }).join('')}
        </div>
      `;
    }

    if (pop === 'model') {
      const defaultLbl = mInfo.cliDefault ? `Default (${mInfo.cliDefault})` : 'CLI Default';
      return `
        <div class="ag-dock-popover ag-dock-popover-right" id="ag-dock-popover" role="menu">
          <div class="ag-dock-pop-head">
            <span>Model · ${esc(adapterMeta(effAid).tabLabel || adapterMeta(effAid).label)}</span>
            <button type="button" class="ag-dock-icon-btn ${state.isSyncingModels ? 'ag-sync-spin' : ''}" id="ag-sync-models" ${state.isSyncingModels ? 'disabled' : ''} title="Đồng bộ model từ CLI" style="width:22px;height:22px">${ICONS.refresh}</button>
          </div>
          <div class="ag-dock-pop-scroll">
            <button type="button" class="ag-dock-pop-item ${!state.selectedModel ? 'is-selected' : ''}" data-dock-model="">
              <span class="ag-dock-pop-check">${!state.selectedModel ? '✓' : ''}</span>
              <span class="ag-dock-pop-col"><strong>${esc(defaultLbl)}</strong></span>
            </button>
            ${mInfo.items.map((it) => {
              const sel = state.selectedModel === it.id;
              const text = it.label && it.label !== it.id ? it.label : it.id;
              return `
                <button type="button" class="ag-dock-pop-item ${sel ? 'is-selected' : ''}" data-dock-model="${esc(it.id)}">
                  <span class="ag-dock-pop-check">${sel ? '✓' : ''}</span>
                  <span class="ag-dock-pop-col"><strong>${esc(text)}</strong></span>
                </button>
              `;
            }).join('')}
          </div>
        </div>
      `;
    }
    return '';
  }

  function buildDockComposerHtml() {
    const curMode = normalizeChatMode(state.selectedMode);
    const isPlanWorkflow = state.workflowMode === 'plan';
    const isGoalWorkflow = state.workflowMode === 'goal';
    const planEngine = normalizePlanEngine(state.planEngine);
    const isMultiPlan = isPlanWorkflow && planEngine === 'multi';
    const displayPermMode = composerPermission();
    const modeInfo = chatModeMeta(displayPermMode);
    const effAid = effectiveAdapterId();
    const activeFile = typeof getActiveFile === 'function' ? getActiveFile() : '';
    const mInfo = getAdapterModelsInfo(effAid);
    const activeModelText = state.selectedModel || '';
    const modeColorClass = modeInfo.cssClass;
    const placeholderText = state.isSending && state.activeConvId
      ? 'Đang chạy — gõ tiếp để xếp hàng follow-up...'
      : isPlanWorkflow
        ? (isMultiPlan ? 'Mô tả bài toán cần lập kế hoạch (Multi-model)...' : 'Mô tả bài toán cần lập kế hoạch (1 model)...')
        : isGoalWorkflow
          ? 'Đặt mục tiêu Goal cần tự thực thi & kiểm chứng...'
          : curMode === 'review'
            ? 'Ask for analysis, review, or proposed diff...'
            : curMode === 'turbo'
              ? 'Run full-auto task in Turbo mode...'
              : 'Do anything';

    const attStripHtml = state.pendingAttachments.length
      ? `
        <div class="ag-att-strip" id="ag-att-strip">
          ${state.pendingAttachments.map((a, idx) => `
            <span class="ag-att-chip" title="${esc(a.path || a.filename)}">
              <span>📎 ${esc(a.filename)}</span>
              ${a.uploading ? '<span style="opacity:.7">…</span>' : `<span style="opacity:.7">${Math.max(1, Math.round((a.size_bytes || 0) / 1024))}KB</span>`}
              <button type="button" class="ag-att-rm" data-rm-att="${idx}" aria-label="Remove attachment">×</button>
            </span>
          `).join('')}
        </div>
      `
      : '';

    const hasDraft = Boolean((state.draftText || '').trim() || state.pendingAttachments.length);

    return `
      <div class="ag-dock-composer-area">
        <div class="ag-dock-env-row">
          <div class="ag-dock-env-left">
            <button type="button" class="ag-dock-env-btn" id="ag-dock-env-btn" title="Local workspace: ${esc(state.selectedProject || '')}">
              ${ICONS.laptop}
            </button>
            ${activeFile ? `
              <button type="button" class="ag-dock-file-chip" id="ag-dock-active-file" title="Chèn @${esc(activeFile)} vào câu hỏi">
                <span>${esc(activeFile.split('/').pop())}</span>
              </button>
            ` : ''}
          </div>
          <div class="ag-dock-env-right">
            ${isPlanWorkflow ? `
              <button type="button" class="ag-dock-meta-tag is-plan" id="ag-toggle-plan-panel" title="Chọn Multi-model hoặc 1 model, tùy chỉnh đội Planning">
                Plan · ${isMultiPlan ? `${state.planningConfig?.team_mode === 'custom' ? 'Tùy chỉnh' : 'Multi'} (${(state.planningConfig?.participants || []).length || 3})` : '1 model'} ${state.planningPanelOpen ? '▴' : '▾'}
              </button>
            ` : isGoalWorkflow ? `
              <span class="ag-dock-meta-tag is-goal">🎯 Goal (${state.goalConfig?.maxIterations || 5}v)</span>
            ` : (activeModelText ? `<span class="ag-dock-meta-tag" title="Model: ${esc(activeModelText)}">${esc(formatShortModelLabel(effAid, activeModelText))}</span>` : '')}
            ${isPlanWorkflow || isGoalWorkflow || displayPermMode !== 'auto' ? `<span class="ag-dock-meta-tag ${esc(modeColorClass)}">${displayPermMode === 'turbo' ? '⚡ ' : ''}${esc(modeInfo.label)}</span>` : ''}
          </div>
        </div>

        <div class="ag-composer-wrap ag-dock-composer-wrap">
          <div class="ag-ac-popup hidden" id="ag-autocomplete" role="listbox"></div>
          ${buildDockPopoverHtml()}
          <div class="ag-composer ag-dock-composer-box ${isPlanWorkflow ? 'is-planning' : (isGoalWorkflow ? 'is-goal' : '')}" id="ag-composer-card">
            ${buildGoalBarHtml()}
            ${isPlanWorkflow && state.planningPanelOpen ? buildPlanningPanelHtml() : ''}
            ${attStripHtml}
            <div class="ag-composer-body">
              <textarea
                id="ag-textarea"
                class="ag-textarea ag-dock-textarea"
                rows="1"
                aria-label="Message input"
                placeholder="${esc(placeholderText)}"
              >${esc(state.draftText)}</textarea>
              <small data-chat-size hidden></small>
            </div>
            <input type="file" id="ag-file-input" multiple style="display:none">
            <div class="ag-dock-toolbar">
              <div class="ag-dock-tb-left">
                <button type="button" class="ag-dock-tb-btn ${state.dockPopover === 'plus' ? 'active' : ''}" id="ag-dock-plus" title="Thêm tệp, @file, Plan hoặc Goal" aria-label="Add context or attachment">
                  ${ICONS.plus}
                </button>
                <button type="button" class="ag-dock-tb-btn ag-dock-shield-btn ${modeColorClass} ${state.dockPopover === 'mode' ? 'active' : ''}" id="ag-dock-mode" ${isPlanWorkflow ? 'disabled' : ''} title="Chế độ: ${esc(modeInfo.label)} — ${esc(modeInfo.desc)}" aria-label="Execution mode">
                  ${chatModeIcon(displayPermMode)}
                </button>
                <button type="button" class="ag-dock-tb-btn ag-dock-wf-btn is-plan ${isPlanWorkflow ? 'active' : ''}" id="ag-toggle-plan-mode" title="Plan Mode (/plan · Shift+Tab)" aria-label="Toggle Plan mode">
                  ${ICONS.planDoc}
                </button>
                <button type="button" class="ag-dock-tb-btn ag-dock-wf-btn is-goal ${isGoalWorkflow ? 'active' : ''}" id="ag-toggle-goal-mode" title="Goal Mode (/goal · Shift+Tab)" aria-label="Toggle Goal mode">
                  ${ICONS.target}
                </button>
              </div>
              <div class="ag-dock-tb-right">
                <button type="button" class="ag-dock-tb-btn ${state.dockPopover === 'model' || state.selectedModel ? 'active-subtle' : ''}" id="ag-dock-model" title="Chọn Model (${esc(state.selectedModel || mInfo.cliDefault || 'CLI Default')})" aria-label="Select model">
                  ${ICONS.brain}
                </button>
                <span class="ag-dock-tb-sep" aria-hidden="true"></span>
                <button type="button" class="ag-dock-tb-btn ${state.auxDrawerOpen ? 'active' : ''}" id="ag-ctx-preview" title="Context, Pinned Files &amp; Runs" aria-label="Context and Runs">
                  ${ICONS.sparkCursor}
                </button>
                <div class="ag-send-slot">
                  ${state.isSending && state.activeJob
                    ? `
                      <button type="button" class="ag-dock-send-btn is-queue" id="ag-queue-btn" title="Xếp hàng tin nhắn tiếp theo (Enter)" aria-label="Queue follow-up">${ICONS.arrowUp}</button>
                      <button type="button" class="ag-dock-send-btn is-stop" id="ag-stop-btn" ${state.isCancelling ? 'disabled' : ''} title="Dừng xử lý" aria-label="Stop">${ICONS.stopSquare}</button>
                    `
                    : `<button type="button" class="ag-dock-send-btn ${hasDraft ? 'is-ready' : ''}" id="ag-send-btn" ${state.isSending ? 'disabled' : ''} title="Gửi (Enter)" aria-label="Send message">${state.isSending ? '<span class="spinner" style="width:14px;height:14px;border-width:2px;border-color:rgba(255,255,255,.35);border-top-color:#fff"></span>' : ICONS.arrowUp}</button>`
                  }
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    `;
  }

  function render({ preserveScroll = false, scrollTop = 0 } = {}) {
    if (state.disposed || isStaleMount()) return;
    if (state.workflowMode !== 'plan' || state.planEngine !== 'multi') state.planAutoExecute = false;
    syncPersist();
    notifyDockHost();
    const conv = state.activeDetail?.conversation || null;
    const msgs = state.activeDetail?.messages || [];
    const sessions = (state.activeDetail?.adapter_sessions || []).filter((s) => s.native_session_id && !/^(sess_|plan_)/.test(s.native_session_id));
    const wis = state.activeDetail?.work_items || [];
    const isEmptyCanvas = !state.activeConvId || (!msgs.length && !state.isSending);
    const isPlanWorkflow = state.workflowMode === 'plan';
    const isGoalWorkflow = state.workflowMode === 'goal';
    const isFactorySelected = state.selectedProject === FACTORY_PROJECT_SLUG;
    const watcherRunning = Boolean(dashboardSummary?.watcher?.running);

    const messagesStreamHtml = isEmptyCanvas ? '' : buildMessagesHtml();
    const hasVizStream = !workspaceDock && hasWideVisualHtml(messagesStreamHtml);

    if (workspaceDock) {
      const effAid = effectiveAdapterId();
      container.innerHTML = `
        <div class="ag-shell ag-workspace-dock ${state.threadsCollapsed ? 'ag-threads-collapsed' : ''}">
          <section class="ag-main ag-dock-main" aria-label="Workspace AI Chat">
            ${buildDockHeaderHtml(isEmptyCanvas, conv)}
            ${(isEmptyCanvas || state.dockViewAll) ? buildDockRecentsHtml() : ''}
            ${isEmptyCanvas ? `
              <div class="ag-dock-center-stage">
                <div class="ag-dock-emblem" aria-hidden="true">${dockEmblemForAdapter(effAid)}</div>
              </div>
            ` : `
              <div class="ag-messages-scroll" id="ag-messages-scroll">
                <div class="ag-messages-inner">
                  ${messagesStreamHtml}
                </div>
              </div>
            `}
            ${buildDockComposerHtml()}
          </section>
          ${buildAuxDrawerHtml()}
        </div>
      `;

      bindEvents();
      bindChatVisualEvents(container);

      const scrollEl = container.querySelector('#ag-messages-scroll');
      if (scrollEl) {
        scrollEl.scrollTop = preserveScroll ? scrollTop : scrollEl.scrollHeight;
      }
      const ta = container.querySelector('#ag-textarea');
      if (ta) autoResizeTextarea(ta);
      return;
    }

    const starters = isPlanWorkflow
      ? [
          { label: 'Thiết kế tính năng', prompt: `Thiết kế kiến trúc và kế hoạch triển khai tính năng mới cho ${projectDisplayName(state.selectedProject) || 'project này'}` },
          { label: 'Tối ưu kiến trúc', prompt: `Phản biện & tối ưu lại kiến trúc hiện tại của ${projectDisplayName(state.selectedProject) || 'project'} để giảm rủi ro và nợ kỹ thuật` },
          { label: 'Bảo mật & kiểm thử', prompt: `Lập kế hoạch nâng cấp bảo mật, hiệu năng và kiểm thử tự động cho ${projectDisplayName(state.selectedProject) || 'project'}` },
        ]
      : isGoalWorkflow
        ? [
            { label: 'Sửa lỗi & pass test 100%', prompt: `Kiểm tra test suite của ${projectDisplayName(state.selectedProject) || 'project'}, sửa triệt để toàn bộ lỗi đang fail và xác minh pass 100%.` },
            { label: 'Refactor & verify', prompt: `Dọn sạch nợ kỹ thuật quan trọng nhất trong ${projectDisplayName(state.selectedProject) || 'project'}, giữ nguyên hành vi và chạy đầy đủ kiểm thử xác minh.` },
            { label: 'Hoàn thiện tính năng', prompt: `Kiểm tra các phần dang dở trong ${projectDisplayName(state.selectedProject) || 'project'}, hoàn thiện end-to-end và chạy verify toàn bộ.` },
          ]
        : isFactorySelected
        ? [
            { label: 'Tổng quan Factory', prompt: 'Tóm tắt tình trạng hiện tại của toàn bộ SoftwareFactory: sức khỏe các project active, storage guard, control plane và các điểm cần chú ý.' },
            { label: 'Project cần chú ý', prompt: 'Dựa trên trạng thái hiện tại của các project và open findings trong SoftwareFactory, việc nào cần ưu tiên xử lý trước?' },
            { label: 'Storage & Control Plane', prompt: 'Kiểm tra nhanh tình trạng Storage Guard, tài nguyên RAM/Governor và các Control Plane runs / findings đang mở.' },
          ]
        : [
            { label: 'Trạng thái & ưu tiên', prompt: `Tóm tắt trạng thái hiện tại, sức khỏe, git changes và các đầu việc ưu tiên tiếp theo của ${state.selectedProject}` },
            { label: 'Kiến trúc & rủi ro', prompt: `Đánh giá tổng quan kiến trúc và rủi ro của project ${state.selectedProject || 'này'}` },
            { label: 'Tìm lỗi tiềm ẩn', prompt: `Kiểm tra nhanh các điểm nghẽn hoặc lỗi tiềm ẩn trong codebase của ${state.selectedProject}` },
          ];

    container.innerHTML = `
      <div class="ag-shell ${isEmbedded ? 'ag-embedded' : ''} ${workspaceDock ? 'ag-workspace-dock' : ''} ${state.threadsCollapsed ? 'ag-threads-collapsed' : ''}">
        <div class="ag-drawer-backdrop" id="ag-drawer-backdrop"></div>
        ${buildSidebarHtml()}
        <section class="ag-main" aria-label="${isUnifiedHome ? 'Dashboard and Agent Chat' : 'Chat workspace'}">
          ${(workspaceDock && isEmptyCanvas) ? '' : `
          <header class="ag-topbar ${isEmptyCanvas ? '' : 'has-thread'}">
            <div class="ag-topbar-left">
              ${(!workspaceDock && state.threadsCollapsed) ? `<button type="button" class="ag-icon-btn" id="ag-open-threads" title="Mở danh sách hội thoại" aria-label="Open thread sidebar">${ICONS.panel}</button>` : ''}
              ${(!workspaceDock && state.threadsCollapsed && !isEmptyCanvas) ? `<button type="button" class="ag-icon-btn" id="ag-top-new-conv" title="Cuộc hội thoại mới" aria-label="New conversation">${ICONS.plus}</button>` : ''}
              ${isUnifiedHome && isEmptyCanvas ? `
                <div class="ag-home-ident">
                  <span class="ag-home-title">SoftwareFactory</span>
                  <span class="ag-watcher-pill ${watcherRunning ? 'is-live' : ''}" title="Auto-Watcher ${watcherRunning ? 'đang chạy' : 'đang tắt'}">
                    <span class="ag-watcher-dot" aria-hidden="true"></span>
                    <span>${watcherRunning ? 'Live' : 'Idle'}</span>
                  </span>
                </div>
              ` : ''}
              ${!isEmptyCanvas && conv ? `
                ${isUnifiedHome ? `<button type="button" class="ag-ghost-btn ag-back-dash-btn" id="ag-back-dashboard" title="Quay lại Dashboard &amp; hội thoại mới">${ICONS.arrowLeft}<span>Dashboard</span></button>` : ''}
                <span class="ag-thread-heading" title="${esc(conv.title || conv.id)}">${esc(conv.title || conv.id)}</span>
                <div class="ag-topbar-meta">
                  <span class="ag-meta-pill">${esc(projectDisplayName(state.selectedProject))}</span>
                  ${sessions.map((s) => `<span class="ag-meta-pill accent" title="Session ${esc(s.native_session_id)}">${esc(s.adapter_id)}</span>`).join('')}
                  ${wis.length ? `<span class="ag-meta-pill">${wis.length} WI</span>` : ''}
                </div>
              ` : ''}
            </div>
            <div class="ag-topbar-right">
              ${isUnifiedHome && isEmptyCanvas ? `
                <button type="button" class="ag-icon-btn ${state.isRefreshingDashboard ? 'ag-sync-spin' : ''}" id="ag-dash-refresh" ${state.isRefreshingDashboard ? 'disabled' : ''} title="Làm mới thông số Dashboard" aria-label="Refresh dashboard">${ICONS.refresh}</button>
                <button type="button" class="ag-ghost-btn" id="ag-dash-new-proj" title="Tạo project mới trong SoftwareFactory">+ New Project</button>
              ` : ''}
              <button type="button" class="ag-icon-btn ${state.auxDrawerOpen ? 'active' : ''}" id="ag-top-aux" title="Context & Activity Drawer" aria-label="Toggle Context Drawer">${ICONS.layers}</button>
              ${!isEmptyCanvas ? `<button type="button" class="ag-icon-btn" id="ag-top-refresh" title="Làm mới hội thoại" aria-label="Refresh conversation">${ICONS.refresh}</button>` : ''}
            </div>
          </header>
          `}

          ${isEmptyCanvas ? `
            <div class="ag-empty-stage ${isUnifiedHome ? 'has-dashboard' : ''}">
              ${isUnifiedHome ? `
                ${buildDashboardOverviewHtml()}
              ` : `
                <div class="ag-hero">
                  <div class="ag-emblem" aria-hidden="true">${ICONS.emblem}</div>
                  <h1 class="ag-greeting">What should we build today?</h1>
                </div>
              `}
              <div class="ag-empty-composer-slot ${isUnifiedHome ? 'is-unified' : ''}">
                ${buildComposerHtml()}
                <div class="ag-starters">
                  ${starters.map((s) => `<button type="button" class="ag-starter-chip" data-starter="${esc(s.prompt)}" title="${esc(s.prompt)}">${esc(s.label)}</button>`).join('')}
                </div>
              </div>
            </div>
          ` : `
            <div class="ag-messages-scroll" id="ag-messages-scroll">
              <div class="ag-messages-inner ${hasVizStream ? 'has-viz-stream' : ''}">
                ${messagesStreamHtml}
              </div>
            </div>
            <div class="ag-composer-dock">
              <div class="ag-composer-dock-inner">
                ${buildComposerHtml()}
              </div>
            </div>
          `}
        </section>
        ${buildAuxDrawerHtml()}
      </div>
    `;

    bindEvents();
    bindChatVisualEvents(container);

    const scrollEl = container.querySelector('#ag-messages-scroll');
    if (scrollEl) {
      scrollEl.scrollTop = preserveScroll ? scrollTop : scrollEl.scrollHeight;
    }
    const ta = container.querySelector('#ag-textarea');
    if (ta) autoResizeTextarea(ta);
  }

  function autoResizeTextarea(ta) {
    ta.style.height = 'auto';
    ta.style.height = Math.min(200, Math.max(44, ta.scrollHeight)) + 'px';
  }

  async function compactActiveConversation() {
    if (!state.activeConvId) {
      if (typeof window.toast === 'function') window.toast('⚠️ Chưa có hội thoại đang mở để nén', 'var(--yellow)');
      return;
    }
    try {
      const { data } = await apiJson(`/api/conversations/${encodeURIComponent(state.activeConvId)}/compact`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      });
      if (data?.ok) {
        if (typeof window.toast === 'function') window.toast('🗜️ Đã nén ngữ cảnh hội thoại');
        await loadDetail(state.activeConvId);
        render();
      } else if (typeof window.toast === 'function') {
        window.toast(`❌ ${data?.error || 'Compact failed'}`, 'var(--red)');
      }
    } catch (err) {
      if (typeof window.toast === 'function') window.toast(`❌ ${err.message}`, 'var(--red)');
    }
  }

  function readFileAsBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ''));
      reader.onerror = () => reject(new Error('Failed to read file'));
      reader.readAsDataURL(file);
    });
  }

  async function addAttachmentFiles(fileList) {
    const generation = state.viewGeneration;
    const files = Array.from(fileList || []);
    if (!files.length) return;
    for (const file of files.slice(0, 6)) {
      if (file.size > 6 * 1024 * 1024) {
        if (typeof window.toast === 'function') window.toast(`⚠️ ${file.name} vượt giới hạn 6MB`, 'var(--yellow)');
        continue;
      }
      let item;
      try {
        const dataUrl = await readFileAsBase64(file);
        if (state.viewGeneration !== generation) return;
        item = {
          filename: file.name || `paste_${Date.now()}.png`,
          size_bytes: file.size || 0,
          data_base64: dataUrl,
          path: '',
          uploading: Boolean(state.activeConvId),
        };
        state.pendingAttachments.push(item);
        render();
        if (state.activeConvId) {
          const { data } = await apiJson(`/api/conversations/${encodeURIComponent(state.activeConvId)}/attachments`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ filename: item.filename, data_base64: dataUrl }),
          });
          item.uploading = false;
          if (data?.ok && data.path) {
            item.path = data.path;
            item.data_base64 = '';
          } else {
            state.pendingAttachments = state.pendingAttachments.filter((a) => a !== item);
            if (typeof window.toast === 'function') window.toast(`❌ Upload ${item.filename}: ${data?.error || 'failed'}`, 'var(--red)');
          }
          render();
        }
      } catch (err) {
        if (item) {
          state.pendingAttachments = state.pendingAttachments.filter((a) => a !== item);
          render();
        }
        if (typeof window.toast === 'function') window.toast(`❌ ${err.message}`, 'var(--red)');
      }
    }
  }

  async function flushPendingAttachments(convId, attachments) {
    const paths = [];
    for (const item of attachments) {
      if (item.path) {
        paths.push(item.path);
        continue;
      }
      if (item.data_base64) {
        const { data } = await apiJson(`/api/conversations/${encodeURIComponent(convId)}/attachments`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ filename: item.filename, data_base64: item.data_base64 }),
        });
        if (!data?.ok || !data.path) throw new Error(data?.error || 'Không thể tải tệp ' + item.filename);
        paths.push(data.path);
      }
    }
    return paths;
  }

  function leaveCurrentThread() {
    if (state.activeConvId && state.activeDetail?.conversation?.id === state.activeConvId) {
      if (state.draftText && !state.autoDraftConvId) state.draftsByThread.set(state.activeConvId, state.draftText);
      else state.draftsByThread.delete(state.activeConvId);
    }
    state.viewGeneration++;
    if (state.selectedMode === 'turbo') state.selectedMode = 'auto';
    stopJobPolling();
    state.planAutoExecute = false;
    state.goalConfig.successCriteria = '';
    state.autoDraftConvId = null;
    state.pendingAttachments = [];
    state.draftText = '';
    state.activeJob = null;
    state.isSending = false;
    state.isCancelling = false;
    state.streamText = '';
    state.streamThoughts = '';
    state.toolEvents = [];
    state.queuedCount = 0;
    state.optimisticHumanText = '';
  }

  function startNewConv(projectSlug = null, { planning = false, goal = false } = {}) {
    const hadActiveConv = Boolean(state.activeConvId);
    leaveCurrentThread();
    if (projectSlug && !fixedProjectSlug) state.selectedProject = projectSlug;
    state.activeConvId = null;
    state.activeDetail = null;
    state.toolEventsExpanded = false;
    state.liveDetailsOpen = false;
    state.autoDraftConvId = null;
    state.composerPopover = '';
    state.escalateDismissed = false;
    state.planningPanelOpen = false;
    state.expandedTraces = new Set();
    if (planning) {
      state.workflowMode = 'plan';
      state.planningConfig = ensureValidPlanningConfig(state.planningConfig);
    } else if (goal) {
      state.workflowMode = 'goal';
    } else {
      state.workflowMode = '';
    }
    if (window.innerWidth <= 900) state.threadsCollapsed = true;
    render();
    container.querySelector('#ag-textarea')?.focus();
    if (isUnifiedHome && hadActiveConv) {
      refreshDashboardData({ silent: true });
    }
  }

  async function handleSlashCommand(rawText) {
    const m = rawText.match(/^\/([a-zA-Z0-9_-]+)(?:\s+([\s\S]*))?$/);
    if (!m) return { handled: false, text: rawText };
    const cmd = m[1].toLowerCase();
    const rest = (m[2] || '').trim();

    if (cmd === 'clear' || cmd === 'new') {
      startNewConv(null);
      return { handled: true };
    }
    if (cmd === 'compact') {
      state.draftText = '';
      await compactActiveConversation();
      return { handled: true };
    }
    if (cmd === 'plan') {
      const lowRest = rest.toLowerCase();
      if (lowRest === 'off' || lowRest === 'exit' || lowRest === 'clear') {
        state.workflowMode = '';
        state.planningPanelOpen = false;
        state.draftText = '';
        render();
        container.querySelector('#ag-textarea')?.focus();
        return { handled: true };
      }
      if (lowRest === 'single' || lowRest === '1') {
        state.workflowMode = 'plan';
        state.planEngine = 'single';
        state.planningPanelOpen = false;
        state.draftText = '';
        render();
        container.querySelector('#ag-textarea')?.focus();
        return { handled: true };
      }
      if (lowRest === 'multi') {
        state.workflowMode = 'plan';
        state.planEngine = 'multi';
        state.planningConfig = ensureValidPlanningConfig(state.planningConfig);
        state.planningPanelOpen = false;
        state.draftText = '';
        render();
        container.querySelector('#ag-textarea')?.focus();
        return { handled: true };
      }
      if (!rest) {
        state.workflowMode = state.workflowMode === 'plan' ? '' : 'plan';
        if (state.workflowMode === 'plan') {
          state.planningConfig = ensureValidPlanningConfig(state.planningConfig);
        }
        state.planningPanelOpen = false;
        state.draftText = '';
        render();
        container.querySelector('#ag-textarea')?.focus();
        return { handled: true };
      }
      state.workflowMode = 'plan';
      state.planningConfig = ensureValidPlanningConfig(state.planningConfig);
      state.planningPanelOpen = false;
      return { handled: false, text: rest };
    }
    if (cmd === 'goal') {
      const lowRest = rest.toLowerCase();
      if (lowRest === 'stop' || lowRest === 'cancel') {
        state.draftText = '';
        if (state.isSending && state.activeJob) {
          await cancelActiveJob();
        } else {
          state.workflowMode = '';
          render();
        }
        return { handled: true };
      }
      if (lowRest === 'off' || lowRest === 'clear' || lowRest === 'exit') {
        state.workflowMode = '';
        state.goalConfig.successCriteria = '';
        state.draftText = '';
        render();
        container.querySelector('#ag-textarea')?.focus();
        return { handled: true };
      }
      if (!rest) {
        state.workflowMode = state.workflowMode === 'goal' ? '' : 'goal';
        state.planningPanelOpen = false;
        state.draftText = '';
        render();
        container.querySelector('#ag-textarea')?.focus();
        return { handled: true };
      }
      state.workflowMode = 'goal';
      state.planningPanelOpen = false;
      return { handled: false, text: rest };
    }
    if (cmd === 'parallel') {
      state.workflowMode = 'plan';
      state.planEngine = 'multi';
      state.planningConfig = ensureValidPlanningConfig(state.planningConfig);
      const nextExec = state.planningConfig.execution_mode === 'parallel_opening' ? 'sequential' : 'parallel_opening';
      state.planningConfig.execution_mode = nextExec;
      savePlanningConfigIfActive();
      if (typeof window.toast === 'function') {
        window.toast(nextExec === 'parallel_opening' ? '⚡ Đã bật Vòng 1 song song (tự co giãn theo RAM)' : 'Đã chuyển Planning sang chế độ tuần tự');
      }
      if (!rest) {
        state.draftText = '';
        render();
        return { handled: true };
      }
      return { handled: false, text: rest };
    }
    if (cmd === 'autoexec') {
      state.workflowMode = 'plan';
      state.planEngine = 'multi';
      state.planningConfig = ensureValidPlanningConfig(state.planningConfig);
      const nextOn = !state.planAutoExecute;
      state.planAutoExecute = nextOn;
      syncPlanningExecutor(state.planningConfig);
      savePlanningConfigIfActive();
      syncPersist();
      if (typeof window.toast === 'function') {
        window.toast(nextOn
          ? 'Đã bật tự triển khai bằng Auto sau đồng thuận cho lượt Plan kế tiếp'
          : 'Đã TẮT tự động triển khai — Plan chỉ lập kế hoạch (read-only)');
      }
      if (!rest) {
        state.draftText = '';
        render();
        return { handled: true };
      }
      return { handled: false, text: rest };
    }
    if (cmd === 'visual') {
      const projKey = state.selectedProject || FACTORY_PROJECT_SLUG;
      const nextOn = !isVisualEnabledForProject(projKey);
      _UI_PERSIST.visualByProject[projKey] = nextOn;
      _savePrefs(_UI_PERSIST);
      if (typeof window.toast === 'function') {
        window.toast(nextOn
          ? `📊 Đã BẬT chế độ Slide & Biểu đồ cho ${projectDisplayName(projKey)}`
          : `📝 Đã TẮT chế độ Slide & Biểu đồ cho ${projectDisplayName(projKey)}`);
      }
      if (!rest) {
        state.draftText = '';
        render();
        container.querySelector('#ag-textarea')?.focus();
        return { handled: true };
      }
      return { handled: false, text: rest, visualMode: nextOn ? 'auto' : 'off' };
    }
    if (cmd === 'slide' || cmd === 'report' || cmd === 'chart') {
      const defaultPrompt = cmd === 'chart'
        ? `Vẽ biểu đồ phân tích số liệu hiện tại của ${projectDisplayName(state.selectedProject)}`
        : `Tạo báo cáo slide tổng quan tình trạng hiện tại của ${projectDisplayName(state.selectedProject)}`;
      return {
        handled: false,
        text: rest || defaultPrompt,
        visualMode: cmd,
      };
    }
    if (cmd === 'review' || cmd === 'auto' || cmd === 'turbo') {
      state.selectedMode = cmd;
      if (state.workflowMode === 'plan' || state.selectedMode === 'review') state.workflowMode = '';
      state.planningPanelOpen = false;
      const mi = chatModeMeta(cmd);
      if (typeof window.toast === 'function') {
        window.toast(`${cmd === 'turbo' ? '⚡ ' : ''}Chế độ: ${mi.label}`);
      }
      if (!rest) {
        state.draftText = '';
        render();
        container.querySelector('#ag-textarea')?.focus();
        return { handled: true };
      }
      return { handled: false, text: rest };
    }
    return { handled: false, text: rawText };
  }

  async function handleSend(overrideText = null, { goalConfigOverride = null, actionMode = '', parseSlash = true } = {}) {
    // Card actions send a separate turn. Never attach or erase the user's pending draft.
    const cardAction = Boolean(goalConfigOverride || actionMode);
    if (cardAction && state.isSending) return;
    const ta = container.querySelector('#ag-textarea');
    // Never send against a newly selected thread while its previous DOM is still visible.
    if (state.activeConvId && state.activeDetail?.conversation?.id !== state.activeConvId) {
      window.toast?.('Đang tải cuộc hội thoại. Vui lòng chờ trước khi gửi.');
      return;
    }
    const generation = state.viewGeneration;
    const stillHere = () => !state.disposed && !isStaleMount() && generation === state.viewGeneration;
    const rawText = (overrideText !== null ? overrideText : (ta?.value || '')).trim();
    if (!rawText && !state.pendingAttachments.length) return;
    if (!cardAction && state.pendingAttachments.some((a) => a.uploading)) {
      window.toast?.('Đang tải tệp. Hãy chờ tải xong rồi gửi.', 'var(--yellow)');
      return;
    }
    if (!state.selectedProject) {
      if (typeof window.toast === 'function') window.toast('⚠️ Hãy chọn một project trước', 'var(--yellow)');
      return;
    }
    state.dockPopover = '';
    state.dockViewAll = false;
    state.composerPopover = '';
    state.escalateDismissed = false;

    // Intercept slash commands first
    let text = rawText;
    let forcedProfile = null;
    let forcedVisualMode = null;
    if (!cardAction && parseSlash && rawText.startsWith('/')) {
      const slashRes = await handleSlashCommand(rawText);
      if (slashRes.handled || !stillHere()) return;
      text = slashRes.text;
      forcedProfile = slashRes.executionProfile || null;
      forcedVisualMode = slashRes.visualMode || null;
    }
    const effectiveVisualMode = forcedVisualMode || (isVisualEnabledForProject(state.selectedProject) ? 'auto' : 'off');

    // Freeze the selected model, workflow (Normal / Plan multi / Plan single / Goal), and permissions before async upload.
    const wf = cardAction ? (goalConfigOverride ? 'goal' : '') : normalizeWorkflowMode(state.workflowMode);
    const planEngine = normalizePlanEngine(state.planEngine);
    const isMultiPlanning = wf === 'plan' && planEngine === 'multi';
    const isSinglePlan = wf === 'plan' && planEngine === 'single';
    const isGoal = wf === 'goal';
    const curPerm = normalizeChatMode(actionMode || state.selectedMode);
    const goalPerm = curPerm === 'turbo' ? 'turbo' : 'auto';
    const sendMode = isMultiPlanning
      ? 'planning'
      : isSinglePlan
        ? 'plan_single'
        : isGoal
          ? 'goal'
          : curPerm;
    const goalPayload = isGoal
      ? {
          max_iterations: Math.max(1, Math.min(10, Number(goalConfigOverride?.max_iterations ?? state.goalConfig?.maxIterations ?? 5))),
          success_criteria: String(goalConfigOverride?.success_criteria ?? state.goalConfig?.successCriteria ?? '').trim(),
          permission_mode: String(goalConfigOverride?.permission_mode || goalPerm),
          ...(goalConfigOverride?.from_plan_id ? { from_plan_id: String(goalConfigOverride.from_plan_id) } : {}),
        }
      : undefined;
    const turn = {
      adapter_id: isMultiPlanning ? '' : (state.selectedAdapter || (state.selectedModel ? effectiveAdapterId() : '')),
      model: isMultiPlanning ? '' : (state.selectedModel || ''),
      mode: sendMode,
      execution_profile: forcedProfile,
      visual_mode: effectiveVisualMode,
      live_cli: true,
      async: true,
    };

    const planPayloadForSend = () => {
      const cfg = ensureValidPlanningConfig(state.planningConfig);
      cfg.auto_execute = state.planAutoExecute;
      const convCfg = state.activeDetail?.conversation?.planning_config;
      const hasPriorTeam = Boolean(
        state.activeConvId
        && convCfg && Array.isArray(convCfg.participants) && convCfg.participants.length >= 2
        && (state.activeDetail?.messages || []).some((m) => m?.metadata?.mode === 'planning' || m?.metadata?.phase)
      );
      if (cfg.team_mode === 'auto' && !hasPriorTeam) {
        return {
          team_mode: 'auto',
          execution_mode: 'parallel_opening',
          auto_execute: Boolean(cfg.auto_execute),
          executor_permission_mode: 'auto',
          max_review_cycles: Number(cfg.max_review_cycles || 3),
        };
      }
      return cfg;
    };

    const planningPayload = isMultiPlanning ? planPayloadForSend() : undefined;
    state.planAutoExecute = false;

    // Mid-turn follow-up queueing when a job is already running!
    if (state.isSending && state.activeConvId && state.activeJob) {
      const targetId = state.activeConvId;
      const queuedAttachments = state.pendingAttachments.splice(0);
      state.draftText = '';
      if (ta) { ta.value = ''; autoResizeTextarea(ta); updateChatSize(ta); }
      if (planningPayload?.auto_execute || queuedAttachments.length || rawText.startsWith('/')) render();
      try {
        const attPaths = await flushPendingAttachments(targetId, queuedAttachments);
        const finalQueued = attPaths.length
          ? `${text}\n\n${attPaths.map((p) => `[Attached file: ${p}]`).join('\n')}`.trim()
          : text;
        const { data } = await apiJson(`/api/conversations/${encodeURIComponent(targetId)}/messages`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: chatBody({
            content: finalQueued,
            ...turn,
            queue_if_busy: true,
            planning_config: planningPayload,
            goal_config: goalPayload,
          }),
        });
        if (!stillHere() || state.activeConvId !== targetId) return;
        if (data?.ok && data.queued) {
          state.queuedCount = Number(data.job?.queued_count ?? (state.queuedCount + 1));
          patchThinkingBanner();
          if (typeof window.toast === 'function') window.toast(`⏳ Đã xếp hàng tin nhắn follow-up (#${state.queuedCount})`);
        } else if (data?.ok && data.job) {
          state.activeJob = data.job;
          connectJobStream(state.activeConvId, data.job.job_id);
        } else {
          throw new Error(data?.error || 'Không thể xếp hàng tin nhắn');
        }
      } catch (err) {
        if (stillHere() && state.activeConvId === targetId) {
          state.draftText = [rawText, state.draftText].filter(Boolean).join('\n');
          state.pendingAttachments = [...new Set([...queuedAttachments, ...state.pendingAttachments])];
          render();
        }
        if (typeof window.toast === 'function') window.toast(`❌ ${err.message}`, 'var(--red)');
      }
      return;
    }

    if (state.isSending) return;

    if (isMultiPlanning) {
      if (!verifiedAdapters.length) {
        if (typeof window.toast === 'function') window.toast('⚠️ Chưa có CLI adapter nào được verify để chạy Planning', 'var(--yellow)');
        return;
      }
      state.planningConfig = ensureValidPlanningConfig(state.planningConfig);
      state.planningPanelOpen = false;
    }

    state.isSending = true;
    state.streamText = '';
    state.streamThoughts = '';
    state.toolEvents = [];
    state.toolEventsExpanded = false;
    state.liveDetailsOpen = false;
    state.queuedCount = 0;
    state.optimisticHumanText = text;
    if (!cardAction) {
      state.draftText = '';
      state.autoDraftConvId = null;
    }

    const wasNewConversation = !state.activeConvId;
    const savedAttachments = cardAction ? [] : state.pendingAttachments.splice(0);
    let createdConv = null;
    let targetConvId = state.activeConvId;

    const rollbackFailedSend = async (errMsg) => {
      if (createdConv && createdConv.id) {
        try {
          await apiJson(`/api/conversations/${encodeURIComponent(createdConv.id)}/discard-empty`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: '{}',
          });
        } catch (_) {}
        if (stillHere() && state.activeConvId === createdConv.id) {
          state.activeConvId = null;
          state.activeDetail = null;
        }
      }
      if (!stillHere()) return;
      state.isSending = false;
      state.activeJob = null;
      state.optimisticHumanText = '';
      if (!cardAction) state.draftText = [rawText, state.draftText].filter(Boolean).join('\n');
      state.pendingAttachments = [...savedAttachments, ...state.pendingAttachments];
      if (errMsg && typeof window.toast === 'function') {
        window.toast(`❌ ${errMsg}`, 'var(--red)');
      }
      if (state.activeConvId) {
        await Promise.all([refreshConversationsList(), loadDetail(state.activeConvId, { keepPolling: true })]).catch(() => {});
      } else {
        await refreshConversationsList().catch(() => {});
      }
      render();
      container.querySelector('#ag-textarea')?.focus();
    };

    try {
      // Create conversation first if starting from empty state (always unified 'standard' chat — Plan/Goal mix per turn!)
      if (wasNewConversation) {
        const createPayload = {
          title: (text || 'Attachment').replace(/\s+/g, ' ').slice(0, 68),
          session_mode: 'standard',
          require_admission: true,
        };
        if (isMultiPlanning) {
          createPayload.planning_config = planningPayload;
        }
        const created = await apiJson(`/api/projects/${encodeURIComponent(state.selectedProject)}/conversations`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(createPayload),
        });
        if (created.data?.ok && created.data.conversation) {
          createdConv = created.data.conversation;
          targetConvId = createdConv.id;
        } else {
          await rollbackFailedSend(created.data?.error || 'Không tạo được hội thoại');
          return;
        }
      }

      const attPaths = await flushPendingAttachments(targetConvId, savedAttachments);
      const fullContent = attPaths.length
        ? `${text}\n\n${attPaths.map((p) => `[Attached file: ${p}]`).join('\n')}`.trim()
        : text;
      if (stillHere()) state.optimisticHumanText = fullContent;

      // For existing conversations, render optimistic bubble immediately.
      // For brand-new conversations, wait until /messages accepts before committing URL/activeConvId.
      if (!wasNewConversation && stillHere()) {
        render();
      }

      const msgPayload = { ...turn, content: fullContent };
      if (isMultiPlanning) {
        msgPayload.planning_config = planningPayload;
      }
      if (goalPayload) {
        msgPayload.goal_config = goalPayload;
      }
      const { status, data } = await apiJson(`/api/conversations/${encodeURIComponent(targetConvId)}/messages`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: chatBody(msgPayload),
      });
      if (!stillHere()) {
        if (!data?.ok) await rollbackFailedSend(data?.error);
        else if (!state.disposed && !isStaleMount()) await refreshConversationsList();
        return;
      }
      if (data && data.ok && data.async && data.job) {
        if (createdConv) {
          state.activeConvId = createdConv.id;
          state.activeDetail = {
            conversation: createdConv,
            messages: [],
            adapter_sessions: [],
            work_items: [],
            runs: [],
          };
          const convEntry = {
            ...createdConv,
            project_slug: createdConv.project_slug || state.selectedProject || fixedProjectSlug || '',
          };
          state.conversations = [convEntry, ...state.conversations.filter((c) => c.id !== convEntry.id)];
        }
        state.activeJob = data.job;
        state.isCancelling = false;
        state.runningJobsByConv.set(targetConvId, {
          job_id: data.job.job_id,
          status: data.job.status || 'running',
          mode: data.job.mode || (isMultiPlanning ? 'planning' : (isGoal ? 'goal' : 'standard')),
          stage: data.job.stage || '',
        });
        render();
        connectJobStream(targetConvId, data.job.job_id);
        return;
      }
      if (!data || !data.ok) {
        await rollbackFailedSend(data?.error || `Gửi tin nhắn thất bại (HTTP ${status})`);
        return;
      }
      if (createdConv) {
        state.activeConvId = createdConv.id;
        state.activeDetail = {
          conversation: createdConv,
          messages: [],
          adapter_sessions: [],
          work_items: [],
          runs: [],
        };
      }
      await Promise.all([refreshConversationsList(), loadDetail(targetConvId)]);
      if (!stillHere()) return;
      state.isSending = false;
      state.optimisticHumanText = '';
      render();
      container.querySelector('#ag-textarea')?.focus();
    } catch (err) {
      await rollbackFailedSend(err?.message || 'Network error');
    }
  }

  function selectProject(slug) {
    if (!slug || fixedProjectSlug || state.selectedProject === slug) return;
    leaveCurrentThread();
    state.activeConvId = null;
    state.activeDetail = null;
    state.selectedProject = slug;
    state.auxContextData = null;
    state.pinnedFiles.clear();
    state.excludedFiles.clear();
  }

  function bindSidebarGroupsEvents(groupsEl) {
    if (!groupsEl) return;
    groupsEl.querySelectorAll('[data-proj-new]').forEach((el) => {
      el.addEventListener('click', (e) => {
        e.stopPropagation();
        startNewConv(el.dataset.projNew);
      });
    });

    groupsEl.querySelectorAll('[data-proj-select]').forEach((el) => {
      const selectProj = () => {
        const slug = el.dataset.projSelect;
        if (!slug || fixedProjectSlug) return;
        selectProject(slug);
        render();
      };
      el.addEventListener('click', selectProj);
      el.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          selectProj();
        }
      });
    });

    groupsEl.querySelectorAll('[data-conv-id]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const id = btn.dataset.convId;
        if (!id) return;
        markConvSeen(id);
        if (state.activeConvId === id && state.isSending && !state.activeJob) return;
        if (state.activeConvId !== id) leaveCurrentThread();
        state.activeConvId = id;
        if (workspaceDock || window.innerWidth <= 900) state.threadsCollapsed = true;
        await loadDetail(id);
        render();
      });
    });

    groupsEl.querySelectorAll('[data-expand-proj]').forEach((btn) => {
      btn.addEventListener('click', () => {
        _UI_PERSIST.expandedProjects.add(btn.dataset.expandProj);
        render();
      });
    });
    groupsEl.querySelectorAll('[data-collapse-proj]').forEach((btn) => {
      btn.addEventListener('click', () => {
        _UI_PERSIST.expandedProjects.delete(btn.dataset.collapseProj);
        render();
      });
    });

    groupsEl.querySelectorAll('[data-rename-conv]').forEach((btn) => {
      btn.addEventListener('click', async (e) => {
        e.stopPropagation();
        const id = btn.dataset.renameConv;
        const cur = state.conversations.find((c) => c.id === id);
        const nextTitle = window.prompt('Đổi tên cuộc hội thoại:', cur?.title || '');
        if (!nextTitle || !nextTitle.trim()) return;
        const { data } = await apiJson(`/api/conversations/${encodeURIComponent(id)}/rename`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ title: nextTitle.trim() }),
        });
        if (data?.ok) {
          await refreshConversationsList();
          if (state.activeConvId === id) await loadDetail(id);
          render();
        }
      });
    });

    groupsEl.querySelectorAll('[data-archive-conv]').forEach((btn) => {
      btn.addEventListener('click', async (e) => {
        e.stopPropagation();
        const id = btn.dataset.archiveConv;
        const { data } = await apiJson(`/api/conversations/${encodeURIComponent(id)}/archive`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: '{}',
        });
        if (data?.ok) {
          state.unreadCompletedConvs.delete(id);
          if (_SEEN_STORE.seenByConv[id]) {
            delete _SEEN_STORE.seenByConv[id];
            _saveSeenStore(_SEEN_STORE);
          }
          if (state.activeConvId === id) {
            leaveCurrentThread();
            state.activeConvId = null;
            state.activeDetail = null;
          }
          await refreshConversationsList();
          if (!state.disposed && !isStaleMount()) render();
          if (typeof window.toast === 'function') window.toast('🗂️ Đã lưu trữ cuộc hội thoại');
        }
      });
    });
  }

  function renderAutocompletePopup() {
    const pop = container.querySelector('#ag-autocomplete');
    if (!pop) return;
    if (!state.acOpen || !state.acItems.length) {
      pop.classList.add('hidden');
      pop.innerHTML = '';
      return;
    }
    const header = state.acMode === 'slash' ? 'Slash Commands' : `Files in ${state.selectedProject}`;
    pop.classList.remove('hidden');
    pop.innerHTML = `
      <div class="ag-ac-head">${esc(header)}</div>
      ${state.acItems.map((it, idx) => `
        <button type="button" class="ag-ac-item ${idx === state.acSelectedIdx ? 'active' : ''}" data-ac-idx="${idx}">
          <span class="ag-ac-item-label">${esc(it.label)}</span>
          ${it.desc ? `<span class="ag-ac-item-desc">${esc(it.desc)}</span>` : ''}
        </button>
      `).join('')}
    `;
    pop.querySelectorAll('[data-ac-idx]').forEach((btn) => {
      btn.addEventListener('mousedown', (e) => {
        e.preventDefault();
        applyAutocompleteItem(Number(btn.dataset.acIdx));
      });
    });
  }

  function closeAutocomplete() {
    state.acOpen = false;
    state.acMode = '';
    state.acItems = [];
    state.acSelectedIdx = 0;
    renderAutocompletePopup();
  }

  function applyAutocompleteItem(idx) {
    const item = state.acItems[idx];
    const ta = container.querySelector('#ag-textarea');
    if (!item || !ta) {
      closeAutocomplete();
      return;
    }
    const pos = ta.selectionStart ?? ta.value.length;
    if (state.acMode === 'slash') {
      if (item.immediate) {
        closeAutocomplete();
        handleSend(item.value);
        return;
      }
      ta.value = `${item.value} `;
      state.draftText = ta.value;
      ta.focus();
      ta.setSelectionRange(ta.value.length, ta.value.length);
    } else if (state.acMode === 'file') {
      const before = ta.value.slice(0, state.acAnchorStart);
      const after = ta.value.slice(pos);
      const insertion = `@${item.value} `;
      ta.value = before + insertion + after;
      state.draftText = ta.value;
      const nextPos = before.length + insertion.length;
      ta.focus();
      ta.setSelectionRange(nextPos, nextPos);
    }
    autoResizeTextarea(ta);
    closeAutocomplete();
  }

  function updateAutocompleteFromTextarea(ta) {
    if (!ta) return;
    const val = ta.value;
    const pos = ta.selectionStart ?? val.length;
    const head = val.slice(0, pos);

    // 1. Slash command at start of prompt
    if (/^\/[a-zA-Z0-9_-]*$/.test(head)) {
      const q = head.toLowerCase();
      const matched = SLASH_COMMANDS.filter((c) => c.cmd.startsWith(q));
      state.acOpen = matched.length > 0;
      state.acMode = 'slash';
      state.acAnchorStart = 0;
      state.acSelectedIdx = 0;
      state.acItems = matched.map((c) => ({
        label: c.cmd,
        desc: c.desc,
        value: c.cmd,
        immediate: c.cmd === '/compact' || c.cmd === '/clear' || c.cmd === '/parallel',
      }));
      renderAutocompletePopup();
      return;
    }

    // 2. @file mention token before cursor
    const atMatch = head.match(/(?:^|\s)@([^\s@]*)$/);
    if (atMatch && state.selectedProject) {
      const query = atMatch[1] || '';
      state.acAnchorStart = pos - query.length - 1;
      state.acMode = 'file';
      const slug = state.selectedProject;
      if (state.fileSearchTimer) clearTimeout(state.fileSearchTimer);
      state.fileSearchTimer = setTimeout(async () => {
        try {
          const { data } = await apiJson(`/api/projects/${encodeURIComponent(slug)}/files?q=${encodeURIComponent(query)}&limit=24`);
          if (state.disposed) return;
          const files = (data && data.ok && Array.isArray(data.files)) ? data.files : [];
          state.acOpen = files.length > 0;
          state.acSelectedIdx = 0;
          state.acItems = files.map((f) => ({ label: `@${f}`, desc: '', value: f }));
          renderAutocompletePopup();
        } catch (_) {
          closeAutocomplete();
        }
      }, query ? 120 : 20);
      return;
    }

    if (state.acOpen) closeAutocomplete();
  }

  function bindEvents() {
    const shell = container.querySelector('.ag-shell');

    container.querySelector('#ag-collapse-threads')?.addEventListener('click', () => {
      state.threadsCollapsed = true;
      render();
    });
    container.querySelector('#ag-open-threads')?.addEventListener('click', () => {
      state.threadsCollapsed = false;
      render();
    });
    container.querySelector('#ag-drawer-backdrop')?.addEventListener('click', () => {
      state.threadsCollapsed = true;
      render();
    });

    container.querySelector('#ag-toggle-search')?.addEventListener('click', () => {
      state.searchOpen = !state.searchOpen;
      if (!state.searchOpen) state.searchQuery = '';
      render();
      if (state.searchOpen) container.querySelector('#ag-search-input')?.focus();
    });

    // Patch ONLY #ag-sb-groups on input so Vietnamese IME composition is never broken!
    const searchInput = container.querySelector('#ag-search-input');
    searchInput?.addEventListener('input', (e) => {
      state.searchQuery = e.target.value;
      const groupsEl = container.querySelector('#ag-sb-groups');
      if (groupsEl) {
        groupsEl.innerHTML = buildSidebarGroupsHtml();
        bindSidebarGroupsEvents(groupsEl);
      }
    });

    bindSidebarGroupsEvents(container.querySelector('#ag-sb-groups'));

    container.querySelector('#ag-new-conv-btn')?.addEventListener('click', () => startNewConv(null, { planning: false }));
    container.querySelector('#ag-top-new-conv')?.addEventListener('click', () => startNewConv(null, { planning: false }));

    container.querySelector('#ag-refresh-threads')?.addEventListener('click', async () => {
      await refreshConversationsList();
      if (state.activeConvId) await loadDetail(state.activeConvId);
      render();
    });
    container.querySelector('#ag-top-refresh')?.addEventListener('click', async () => {
      await refreshConversationsList();
      if (state.activeConvId) await loadDetail(state.activeConvId);
      render();
    });

    // Unified Dashboard controls
    container.querySelector('#ag-dash-refresh')?.addEventListener('click', async () => {
      await refreshDashboardData({ silent: false });
      if (typeof window.loadDashboard === 'function') {
        window.loadDashboard().catch(() => {});
      }
    });
    container.querySelector('#ag-dash-new-proj')?.addEventListener('click', () => {
      if (typeof window.showNewProject === 'function') window.showNewProject();
    });
    container.querySelector('#ag-back-dashboard')?.addEventListener('click', () => {
      startNewConv(null, { planning: false });
    });
    container.querySelectorAll('[data-dash-nav]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const target = btn.dataset.dashNav;
        if (target && typeof window.navigateTo === 'function') {
          window.navigateTo(target);
        }
      });
    });
    container.querySelectorAll('[data-dash-open-conv]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const convId = btn.dataset.dashOpenConv;
        if (!convId) return;
        markConvSeen(convId);
        leaveCurrentThread();
        state.activeConvId = convId;
        state.activeDetail = null;
        syncPersist();
        render();
        await loadDetail(convId);
        if (!state.disposed && !isStaleMount() && state.activeConvId === convId) {
          render();
        }
      });
    });
    container.querySelectorAll('[data-dash-select-proj]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const slug = btn.dataset.dashSelectProj;
        if (!slug || fixedProjectSlug) return;
        selectProject(slug);
        render();
        container.querySelector('#ag-textarea')?.focus();
      });
    });
    container.querySelectorAll('[data-dash-open-proj]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const slug = btn.dataset.dashOpenProj;
        if (slug && typeof window.navigateTo === 'function') {
          window.navigateTo('project', { project: slug, tab: 'overview' });
        }
      });
    });
    container.querySelectorAll('[data-dash-open-ide]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const slug = btn.dataset.dashOpenIde;
        if (slug && typeof window.navigateTo === 'function') {
          window.navigateTo('workspace', { project: slug });
        }
      });
    });
    container.querySelectorAll('[data-dash-ask-prompt]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const slug = btn.dataset.dashAskProject;
        const prompt = btn.dataset.dashAskPrompt;
        if (slug && projectMap.has(slug) && !fixedProjectSlug) {
          selectProject(slug);
        }
        if (prompt) handleSend(prompt, { parseSlash: false });
      });
    });
    container.querySelector('#ag-dash-verify-sb')?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      btn.textContent = '⏳ Verifying...';
      try {
        const { data } = await apiJson('/api/sandbox/verify', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
        if (typeof window.toast === 'function') {
          window.toast(
            data?.ok && data.report?.ok
              ? '🛡️ ExecutionSandbox AC-26 verified (7/7 PASS)'
              : `⚠️ Sandbox verify: ${data?.report?.error || data?.error || 'failed'}`,
            data?.ok && data.report?.ok ? 'var(--green)' : 'var(--yellow)'
          );
        }
        await refreshDashboardData({ silent: true });
      } finally {
        btn.disabled = false;
      }
    });

    // Composer selectors
    container.querySelector('#ag-proj-select')?.addEventListener('change', (e) => {
      const nextProj = e.target.value;
      if (!nextProj) return;
      selectProject(nextProj);
      render();
    });

    const syncModelsFromCli = async ({ silent = false } = {}) => {
      if (state.isSyncingModels) return;
      state.isSyncingModels = true;
      render();
      try {
        const { data } = await apiJson('/api/ai-cli?refresh_models=1');
        if (data && data.ok && Array.isArray(data.adapters)) {
          syncDynamicAdapterMeta(data.adapters);
          cliAdaptersMap = new Map(data.adapters.map((a) => [a.id, a]));
          restoreModelForCurrentAdapter();
          if (state.planningConfig?.team_mode !== 'custom') {
            state.planningConfig = ensureValidPlanningConfig(state.planningConfig);
          }
          if (!silent && typeof window.toast === 'function') {
            const summary = data.adapters
              .filter((a) => a.installed)
              .map((a) => `${a.id}: ${(a.available_model_items || a.available_models || []).length}`)
              .join(' · ');
            window.toast(`🔄 Đã đồng bộ model từ CLI (${summary || 'done'})`);
          }
        }
      } catch (err) {
        if (!silent && typeof window.toast === 'function') window.toast(`❌ Sync models failed: ${err.message}`, 'var(--red)');
      } finally {
        state.isSyncingModels = false;
        if (!state.disposed) render();
      }
    };

    const ensureModelsSyncedOnce = () => {
      if (state.didAutoSyncModels || state.isSyncingModels) return;
      const anyCached = verifiedAdapters.some((a) => getAdapterModelsInfo(a.adapter_id).items.length > 0);
      if (!anyCached && verifiedAdapters.length) {
        state.didAutoSyncModels = true;
        syncModelsFromCli({ silent: true });
      }
    };

    container.querySelector('#ag-sync-models')?.addEventListener('click', (e) => {
      e.stopPropagation();
      syncModelsFromCli({ silent: false });
    });

    // Unified Composer Popovers (+ and Model)
    container.querySelector('#ag-composer-plus')?.addEventListener('click', (e) => {
      e.stopPropagation();
      if (!state.activeConvId) {
        container.querySelector('#ag-file-input')?.click();
        return;
      }
      state.planningPanelOpen = false;
      state.composerPopover = state.composerPopover === 'plus' ? '' : 'plus';
      render();
    });
    container.querySelector('#ag-composer-model-btn')?.addEventListener('click', (e) => {
      e.stopPropagation();
      state.planningPanelOpen = false;
      const next = state.composerPopover === 'model' ? '' : 'model';
      state.composerPopover = next;
      render();
      if (next === 'model') ensureModelsSyncedOnce();
    });
    container.querySelector('#ag-cpop-attach')?.addEventListener('click', () => {
      state.composerPopover = '';
      render();
      container.querySelector('#ag-file-input')?.click();
    });
    container.querySelector('#ag-cpop-compact')?.addEventListener('click', () => {
      state.composerPopover = '';
      compactActiveConversation();
    });
    container.querySelectorAll('[data-cpop-pick-adapter]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const aid = btn.dataset.cpopPickAdapter || '';
        const mid = btn.dataset.cpopPickModel || '';
        state.selectedAdapter = aid;
        state.selectedModel = mid;
        if (aid) _UI_PERSIST.modelsByAdapter[aid] = mid;
        state.composerPopover = '';
        syncPersist();
        render();
      });
    });

    // Smart escalation chip (large task -> Plan)
    container.querySelector('#ag-escalate-plan-btn')?.addEventListener('click', () => {
      state.workflowMode = 'plan';
      state.planningConfig = ensureValidPlanningConfig(state.planningConfig);
      state.planningPanelOpen = false;
      state.composerPopover = '';
      state.escalateDismissed = false;
      syncPersist();
      render();
      const input = container.querySelector('#ag-textarea');
      if (input) {
        autoResizeTextarea(input);
        input.focus();
      }
    });
    container.querySelector('#ag-escalate-dismiss')?.addEventListener('click', () => {
      state.escalateDismissed = true;
      const row = container.querySelector('#ag-escalate-row');
      if (row) row.hidden = true;
    });

    // Codex-style Plan & Goal toggle pills (mixable inside any normal chat)
    container.querySelector('#ag-toggle-plan-mode')?.addEventListener('click', () => {
      state.composerPopover = '';
      state.dockPopover = '';
      if (state.workflowMode === 'plan') {
        state.workflowMode = '';
        state.planningPanelOpen = false;
      } else {
        state.workflowMode = 'plan';
        state.planningConfig = ensureValidPlanningConfig(state.planningConfig);
        state.planningPanelOpen = false;
      }
      syncPersist();
      render();
      container.querySelector('#ag-textarea')?.focus();
    });

    container.querySelector('#ag-toggle-goal-mode')?.addEventListener('click', () => {
      state.composerPopover = '';
      state.dockPopover = '';
      state.planningPanelOpen = false;
      if (state.workflowMode === 'goal') {
        state.workflowMode = '';
      } else {
        state.workflowMode = 'goal';
      }
      syncPersist();
      render();
      container.querySelector('#ag-textarea')?.focus();
    });

    container.querySelectorAll('[data-plan-engine]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const nextEng = normalizePlanEngine(btn.dataset.planEngine);
        state.planEngine = nextEng;
        if (nextEng === 'multi') {
          state.planningConfig = ensureValidPlanningConfig(state.planningConfig);
        }
        syncPersist();
        render();
      });
    });

    // Goal Mode inline bar bindings (update state without re-rendering on typing to keep IME intact)
    container.querySelector('#ag-goal-criteria')?.addEventListener('input', (e) => {
      state.goalConfig.successCriteria = e.target.value;
    });
    container.querySelector('#ag-goal-max-iters')?.addEventListener('change', (e) => {
      const n = Number(e.target.value);
      state.goalConfig.maxIterations = Number.isFinite(n) ? Math.max(1, Math.min(10, Math.round(n))) : 5;
      syncPersist();
    });
    container.querySelector('#ag-goal-exit')?.addEventListener('click', () => {
      state.workflowMode = '';
      state.goalConfig.successCriteria = '';
      syncPersist();
      render();
      container.querySelector('#ag-textarea')?.focus();
    });
    container.querySelector('#ag-goal-bar-stop')?.addEventListener('click', () => cancelActiveJob());

    container.querySelector('#ag-mode-select')?.addEventListener('change', (e) => {
      state.selectedMode = normalizeChatMode(e.target.value);
      state.composerPopover = '';
      state.planningPanelOpen = false;
      syncPersist();
      render();
    });

    // Compact Planning Team Popover events
    container.querySelector('#ag-toggle-plan-panel')?.addEventListener('click', (e) => {
      e.stopPropagation();
      state.composerPopover = '';
      state.planningPanelOpen = !state.planningPanelOpen;
      render();
      if (state.planningPanelOpen) ensureModelsSyncedOnce();
    });

    container.querySelector('#ag-plan-team-custom')?.addEventListener('change', (e) => {
      const wantCustom = Boolean(e.target.checked);
      if (wantCustom) {
        state.planningConfig = ensureValidPlanningConfig(state.planningConfig);
        state.planningConfig.team_mode = 'custom';
      } else {
        const keepCycles = Number(state.planningConfig?.max_review_cycles || 3);
        state.planningConfig = {
          ...buildDefaultPlanningConfig(3),
          team_mode: 'auto',
          max_review_cycles: keepCycles,
        };
      }
      savePlanningConfigIfActive();
      syncPersist();
      render();
    });

    container.querySelector('#ag-plan-add-agent')?.addEventListener('click', () => {
      const list = state.planningConfig.participants || [];
      if (list.length >= 3) return;
      state.planningConfig.team_mode = 'custom';
      const usedRoles = new Set(list.map((p) => p.role));
      const nextRole = PLANNING_ROLE_ORDER.find((r) => !usedRoles.has(r)) || 'pragmatist';
      const rm = roleMeta(nextRole);
      const usedKeys = new Set(list.map((p) => `${p.adapter_id}::${p.model || getAdapterModelsInfo(p.adapter_id).cliDefault || ''}`));
      const adapters = verifiedAdapters.map((a) => a.adapter_id);
      const nextAid = adapters.find((a) => !list.some((p) => p.adapter_id === a))
        || adapters[list.length % Math.max(1, adapters.length)]
        || '';
      const nextModel = nextAid ? pickDistinctModel(nextAid, usedKeys) : '';
      list.push({
        id: `agent_${list.length + 1}`,
        name: rm.name,
        role: nextRole,
        persona: rm.persona,
        adapter_id: nextAid,
        model: nextModel,
        is_lead: false,
      });
      syncPlanningExecutor(state.planningConfig);
      savePlanningConfigIfActive();
      syncPersist();
      render();
    });

    container.querySelectorAll('[data-plan-role]').forEach((sel) => {
      sel.addEventListener('change', (e) => {
        const idx = Number(sel.dataset.planRole);
        const p = state.planningConfig.participants[idx];
        if (!p) return;
        const rk = e.target.value;
        const rm = roleMeta(rk);
        p.role = rk;
        p.name = rm.name;
        p.persona = rm.persona;
        state.planningConfig.team_mode = 'custom';
        const archIdx = state.planningConfig.participants.findIndex((x) => x.role === 'architect');
        state.planningConfig.participants.forEach((x, i) => { x.is_lead = i === (archIdx >= 0 ? archIdx : 0); });
        syncPlanningExecutor(state.planningConfig);
        savePlanningConfigIfActive();
        syncPersist();
        render();
      });
    });

    container.querySelectorAll('[data-plan-adapter-model]').forEach((sel) => {
      sel.addEventListener('change', (e) => {
        const idx = Number(sel.dataset.planAdapterModel);
        const p = state.planningConfig.participants[idx];
        if (!p) return;
        const { adapter_id: nextAid, model: nextModel } = decodeAdapterModelVal(e.target.value);
        p.adapter_id = nextAid;
        p.model = nextModel;
        state.planningConfig.team_mode = 'custom';
        syncPlanningExecutor(state.planningConfig);
        savePlanningConfigIfActive();
        syncPersist();
        render();
      });
    });

    container.querySelector('#ag-plan-auto-exec')?.addEventListener('change', (e) => {
      state.planAutoExecute = Boolean(e.target.checked);
      syncPlanningExecutor(state.planningConfig);
      savePlanningConfigIfActive();
      syncPersist();
      render();
    });

    container.querySelector('#ag-plan-max-cycles')?.addEventListener('change', (e) => {
      const n = Number(e.target.value);
      state.planningConfig.max_review_cycles = Number.isFinite(n) ? Math.max(1, Math.min(5, Math.round(n))) : 3;
      savePlanningConfigIfActive();
      syncPersist();
      render();
    });

    container.querySelectorAll('[data-plan-remove]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const idx = Number(btn.dataset.planRemove);
        const list = state.planningConfig.participants;
        if (list.length <= 2) return;
        state.planningConfig.team_mode = 'custom';
        list.splice(idx, 1);
        const archIdx = list.findIndex((x) => x.role === 'architect');
        list.forEach((p, i) => {
          p.id = `agent_${i + 1}`;
          p.is_lead = i === (archIdx >= 0 ? archIdx : 0);
        });
        syncPlanningExecutor(state.planningConfig);
        savePlanningConfigIfActive();
        syncPersist();
        render();
      });
    });

    // Close composer popovers & plan overflow menus when clicking outside
    shell?.addEventListener('click', (e) => {
      let needRender = false;
      if (
        state.composerPopover
        && !e.target.closest('#ag-composer-popover')
        && !e.target.closest('#ag-composer-plus')
        && !e.target.closest('#ag-composer-model-btn')
      ) {
        state.composerPopover = '';
        needRender = true;
      }
      if (
        state.planningPanelOpen
        && !e.target.closest('#ag-plan-panel')
        && !e.target.closest('#ag-toggle-plan-panel')
      ) {
        state.planningPanelOpen = false;
        needRender = true;
      }
      if (!e.target.closest('[data-plan-more-wrap]')) {
        container.querySelectorAll('details.ag-plan-more[open]').forEach((d) => { d.open = false; });
      }
      if (needRender) render({ preserveScroll: true, scrollTop: container.querySelector('#ag-messages-scroll')?.scrollTop || 0 });
    });

    // Persist expanded/collapsed state for planning traces and live details across SSE renders
    container.querySelectorAll('details.ag-plan-trace[data-trace-key]').forEach((el) => {
      el.addEventListener('toggle', () => {
        const key = el.dataset.traceKey;
        if (!key) return;
        if (el.open) state.expandedTraces.add(key);
        else state.expandedTraces.delete(key);
      });
    });
    container.querySelector('#ag-live-details')?.addEventListener('toggle', (e) => {
      state.liveDetailsOpen = Boolean(e.currentTarget.open);
    });

    // Toggle Auxiliary Context & Activity Drawer
    const toggleAuxDrawer = () => {
      state.auxDrawerOpen = !state.auxDrawerOpen;
      render();
      if (state.auxDrawerOpen && !state.auxContextData) {
        loadAuxContext();
      }
    };
    container.querySelector('#ag-ctx-preview')?.addEventListener('click', toggleAuxDrawer);
    container.querySelector('#ag-top-aux')?.addEventListener('click', toggleAuxDrawer);
    container.querySelector('#ag-aux-close')?.addEventListener('click', () => {
      state.auxDrawerOpen = false;
      render();
    });
    container.querySelector('#ag-aux-refresh')?.addEventListener('click', () => loadAuxContext());
    container.querySelector('#ag-aux-compact')?.addEventListener('click', () => compactActiveConversation());

    container.querySelectorAll('[data-aux-pin]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const fp = btn.dataset.auxPin;
        if (!fp) return;
        if (state.pinnedFiles.has(fp)) state.pinnedFiles.delete(fp);
        else {
          state.pinnedFiles.add(fp);
          state.excludedFiles.delete(fp);
        }
        loadAuxContext();
      });
    });
    container.querySelectorAll('[data-aux-excl]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const fp = btn.dataset.auxExcl;
        if (!fp) return;
        if (state.excludedFiles.has(fp)) state.excludedFiles.delete(fp);
        else {
          state.excludedFiles.add(fp);
          state.pinnedFiles.delete(fp);
        }
        loadAuxContext();
      });
    });

    // Workspace Dock UI bindings (Codex / Claude Code panel mode)
    if (workspaceDock) {
      container.querySelector('#ag-dock-back')?.addEventListener('click', () => {
        state.dockPopover = '';
        state.dockViewAll = false;
        startNewConv(fixedProjectSlug || state.selectedProject, { planning: false });
      });
      container.querySelector('#ag-dock-new')?.addEventListener('click', () => {
        state.dockPopover = '';
        state.dockViewAll = false;
        startNewConv(fixedProjectSlug || state.selectedProject, { planning: false });
      });
      container.querySelector('#ag-dock-history')?.addEventListener('click', () => {
        state.dockPopover = '';
        state.dockViewAll = !state.dockViewAll;
        render();
        if (state.dockViewAll) container.querySelector('#ag-dock-search')?.focus();
      });
      container.querySelector('#ag-dock-view-all')?.addEventListener('click', () => {
        state.dockViewAll = !state.dockViewAll;
        render();
        if (state.dockViewAll) container.querySelector('#ag-dock-search')?.focus();
      });
      container.querySelector('#ag-dock-search')?.addEventListener('input', (e) => {
        state.dockSearch = e.target.value;
        const pos = e.target.selectionStart;
        render();
        const inp = container.querySelector('#ag-dock-search');
        if (inp) {
          inp.focus();
          try { inp.setSelectionRange(pos, pos); } catch (_) {}
        }
      });
      container.querySelector('#ag-dock-settings')?.addEventListener('click', (e) => {
        e.stopPropagation();
        state.dockPopover = state.dockPopover === 'model' ? '' : 'model';
        render();
      });
      container.querySelector('#ag-dock-plus')?.addEventListener('click', (e) => {
        e.stopPropagation();
        state.dockPopover = state.dockPopover === 'plus' ? '' : 'plus';
        render();
      });
      container.querySelector('#ag-dock-mode')?.addEventListener('click', (e) => {
        e.stopPropagation();
        state.dockPopover = state.dockPopover === 'mode' ? '' : 'mode';
        render();
      });
      container.querySelector('#ag-dock-model')?.addEventListener('click', (e) => {
        e.stopPropagation();
        state.dockPopover = state.dockPopover === 'model' ? '' : 'model';
        render();
      });
      container.querySelector('#ag-dock-active-file')?.addEventListener('click', () => {
        const af = typeof getActiveFile === 'function' ? getActiveFile() : '';
        if (af) container._agApi?.insertPrompt(`@${af}`);
      });
      container.querySelector('#ag-dock-env-btn')?.addEventListener('click', () => {
        const af = typeof getActiveFile === 'function' ? getActiveFile() : '';
        if (af) {
          container._agApi?.insertPrompt(`@${af}`);
        } else if (typeof window.toast === 'function') {
          window.toast(`💻 Local workspace: ${state.selectedProject}`);
        }
      });

      // Inline recent chat selection + rename/archive
      container.querySelectorAll('[data-dock-conv]').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const cid = btn.dataset.dockConv;
          if (!cid) return;
          markConvSeen(cid);
          state.dockPopover = '';
          state.dockViewAll = false;
          if (state.activeConvId !== cid) leaveCurrentThread();
          state.activeConvId = cid;
          await loadDetail(cid);
          render();
        });
      });
      container.querySelectorAll('.ag-dock-chat-actions [data-rename-conv]').forEach((btn) => {
        btn.addEventListener('click', async (e) => {
          e.stopPropagation();
          const cid = btn.dataset.renameConv;
          const cur = state.conversations.find((c) => c.id === cid);
          const nextTitle = window.prompt('Đổi tên cuộc hội thoại:', cur?.title || '');
          if (!nextTitle || !nextTitle.trim()) return;
          const { data } = await apiJson(`/api/conversations/${encodeURIComponent(cid)}/rename`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ title: nextTitle.trim() }),
          });
          if (data?.ok) {
            await refreshConversationsList();
            if (state.activeConvId === cid) await loadDetail(cid);
            render();
          }
        });
      });
      container.querySelectorAll('.ag-dock-chat-actions [data-archive-conv]').forEach((btn) => {
        btn.addEventListener('click', async (e) => {
          e.stopPropagation();
          const cid = btn.dataset.archiveConv;
          if (!window.confirm('Lưu trữ cuộc hội thoại này?')) return;
          const { data } = await apiJson(`/api/conversations/${encodeURIComponent(cid)}/archive`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: '{}',
          });
          if (data?.ok) {
            state.unreadCompletedConvs.delete(cid);
            if (_SEEN_STORE.seenByConv[cid]) {
              delete _SEEN_STORE.seenByConv[cid];
              _saveSeenStore(_SEEN_STORE);
            }
            if (state.activeConvId === cid) {
              leaveCurrentThread();
              state.activeConvId = null;
              state.activeDetail = null;
            }
            await refreshConversationsList();
            if (!state.disposed && !isStaleMount()) render();
          }
        });
      });

      // Popover action bindings
      container.querySelector('#ag-pop-attach')?.addEventListener('click', () => {
        state.dockPopover = '';
        render();
        container.querySelector('#ag-file-input')?.click();
      });
      container.querySelector('#ag-pop-mention-file')?.addEventListener('click', () => {
        const af = typeof getActiveFile === 'function' ? getActiveFile() : '';
        state.dockPopover = '';
        render();
        if (af) container._agApi?.insertPrompt(`@${af}`);
      });
      container.querySelector('#ag-pop-planning')?.addEventListener('click', () => {
        state.dockPopover = '';
        if (state.workflowMode === 'plan') {
          state.workflowMode = '';
          state.planningPanelOpen = false;
        } else {
          state.workflowMode = 'plan';
          state.planningConfig = ensureValidPlanningConfig(state.planningConfig);
          state.planningPanelOpen = false;
        }
        render();
      });
      container.querySelector('#ag-pop-goal')?.addEventListener('click', () => {
        state.dockPopover = '';
        state.planningPanelOpen = false;
        if (state.workflowMode === 'goal') {
          state.workflowMode = '';
        } else {
          state.workflowMode = 'goal';
        }
        render();
      });
      container.querySelector('#ag-pop-compact')?.addEventListener('click', () => {
        state.dockPopover = '';
        compactActiveConversation();
      });
      container.querySelectorAll('[data-dock-mode]').forEach((btn) => {
        btn.addEventListener('click', () => {
          state.selectedMode = normalizeChatMode(btn.dataset.dockMode);
          if (state.workflowMode === 'plan' || state.selectedMode === 'review') state.workflowMode = '';
          state.planningPanelOpen = false;
          state.dockPopover = '';
          render();
        });
      });
      container.querySelectorAll('[data-dock-model]').forEach((btn) => {
        btn.addEventListener('click', () => {
          const val = btn.dataset.dockModel || '';
          const effAid = effectiveAdapterId();
          if (val && !state.selectedAdapter && effAid) {
            state.selectedAdapter = effAid;
          }
          state.selectedModel = val;
          if (effAid) _UI_PERSIST.modelsByAdapter[effAid] = val;
          state.dockPopover = '';
          render();
        });
      });

      // Close dock popover when clicking outside inside dock
      shell?.addEventListener('click', (e) => {
        if (state.dockPopover && !e.target.closest('#ag-dock-popover') && !e.target.closest('#ag-dock-plus') && !e.target.closest('#ag-dock-mode') && !e.target.closest('#ag-dock-model') && !e.target.closest('#ag-dock-settings')) {
          state.dockPopover = '';
          render();
        }
      });
    }

    // Attachments: file picker, remove, clipboard paste, drag & drop
    const fileInput = container.querySelector('#ag-file-input');
    container.querySelector('#ag-attach-btn')?.addEventListener('click', () => fileInput?.click());
    fileInput?.addEventListener('change', (e) => {
      addAttachmentFiles(e.target.files);
      e.target.value = '';
    });
    container.querySelectorAll('[data-rm-att]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const idx = Number(btn.dataset.rmAtt);
        state.pendingAttachments.splice(idx, 1);
        render();
      });
    });
    const composerCard = container.querySelector('#ag-composer-card');
    if (composerCard) {
      composerCard.addEventListener('dragover', (e) => {
        e.preventDefault();
        composerCard.classList.add('is-dragover');
      });
      composerCard.addEventListener('dragleave', () => composerCard.classList.remove('is-dragover'));
      composerCard.addEventListener('drop', (e) => {
        e.preventDefault();
        composerCard.classList.remove('is-dragover');
        if (e.dataTransfer?.files?.length) addAttachmentFiles(e.dataTransfer.files);
      });
    }

    // Textarea input, paste images, slash/@file autocomplete & Enter to send/queue
    const ta = container.querySelector('#ag-textarea');
    updateChatSize(ta);
    ta?.addEventListener('input', () => {
      updateChatSize(ta);
      state.draftText = ta.value;
      state.autoDraftConvId = null;
      autoResizeTextarea(ta);
      updateAutocompleteFromTextarea(ta);
      if (!ta.value.trim()) state.escalateDismissed = false;
      const escRow = container.querySelector('#ag-escalate-row');
      if (escRow) {
        const shouldShow = !state.workflowMode && !state.isSending && !state.escalateDismissed && hasBigTaskSignal(ta.value);
        escRow.hidden = !shouldShow;
      }
      if (workspaceDock) {
        const sBtn = container.querySelector('#ag-send-btn');
        if (sBtn) sBtn.classList.toggle('is-ready', Boolean(ta.value.trim() || state.pendingAttachments.length));
      }
    });
    ta?.addEventListener('paste', (e) => {
      const files = Array.from(e.clipboardData?.files || []);
      if (files.length) {
        e.preventDefault();
        addAttachmentFiles(files);
      }
    });
    ta?.addEventListener('keydown', (e) => {
      if (state.acOpen && state.acItems.length) {
        if (e.key === 'ArrowDown') {
          e.preventDefault();
          state.acSelectedIdx = (state.acSelectedIdx + 1) % state.acItems.length;
          renderAutocompletePopup();
          return;
        }
        if (e.key === 'ArrowUp') {
          e.preventDefault();
          state.acSelectedIdx = (state.acSelectedIdx - 1 + state.acItems.length) % state.acItems.length;
          renderAutocompletePopup();
          return;
        }
        if ((e.key === 'Tab' || e.key === 'Enter') && !e.shiftKey && !e.isComposing) {
          e.preventDefault();
          applyAutocompleteItem(state.acSelectedIdx);
          return;
        }
        if (e.key === 'Escape') {
          e.preventDefault();
          closeAutocomplete();
          return;
        }
      }
      if (e.key === 'Tab' && e.shiftKey && !state.acOpen && !e.isComposing) {
        e.preventDefault();
        const nextWf = state.workflowMode === '' ? 'plan' : (state.workflowMode === 'plan' ? 'goal' : '');
        state.workflowMode = nextWf;
        state.planningPanelOpen = false;
        state.composerPopover = '';
        if (nextWf === 'plan') state.planningConfig = ensureValidPlanningConfig(state.planningConfig);
        syncPersist();
        render();
        const nextTa = container.querySelector('#ag-textarea');
        if (nextTa) {
          nextTa.focus();
          nextTa.setSelectionRange(nextTa.value.length, nextTa.value.length);
        }
        return;
      }
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        handleSend();
      }
    });

    container.querySelector('#ag-send-btn')?.addEventListener('click', () => handleSend());
    container.querySelector('#ag-queue-btn')?.addEventListener('click', () => handleSend());
    container.querySelector('#ag-stop-btn')?.addEventListener('click', () => cancelActiveJob());
    container.querySelector('#ag-stop-inline')?.addEventListener('click', () => cancelActiveJob());

    const liveToolsEl = container.querySelector('#ag-live-tools');
    if (liveToolsEl) {
      liveToolsEl._lastHtml = renderToolEventsHtml(state.toolEvents);
      liveToolsEl.addEventListener('click', (e) => {
        const toggleBtn = e.target?.closest?.('[data-toggle-tools]');
        if (!toggleBtn) return;
        state.toolEventsExpanded = !state.toolEventsExpanded;
        const nextHtml = renderToolEventsHtml(state.toolEvents);
        liveToolsEl.innerHTML = nextHtml;
        liveToolsEl._lastHtml = nextHtml;
        liveToolsEl.classList.toggle('is-expanded', Boolean(state.toolEventsExpanded && state.toolEvents.length > MAX_RECENT_TOOL_EVENTS));
      });
    }

    // Starter prompt chips
    container.querySelectorAll('[data-starter]').forEach((chip) => {
      chip.addEventListener('click', () => handleSend(chip.dataset.starter));
    });

    // Replay & inline Diff/Approval modal links
    container.querySelectorAll('[data-chat-replay]').forEach((btn) => {
      btn.addEventListener('click', () => window.sfControlPlane?.openReplayModal(btn.dataset.chatReplay));
    });
    container.querySelectorAll('[data-chat-diff]').forEach((btn) => {
      btn.addEventListener('click', () => window.sfDiffApproval?.openDiffApprovalModal(btn.dataset.chatDiff, async () => {
        if (state.activeConvId) {
          await loadDetail(state.activeConvId);
          render();
        }
      }));
    });

    // Clickable workspace file preview links
    container.querySelectorAll('[data-open-file]').forEach((el) => {
      el.addEventListener('click', (e) => {
        e.stopPropagation();
        if (typeof onOpenFile === 'function') {
          onOpenFile(el.dataset.openFile, el.dataset.fileLines || '');
        } else {
          openFilePreviewModal(el.dataset.openFile, currentProjectObj());
        }
      });
    });

    // Clarification & Final Plan CTA buttons
    const msgs = state.activeDetail?.messages || [];
    container.querySelectorAll('[data-kickoff-run]').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (state.isSending) return;
        const msg = msgs[Number(btn.dataset.kickoffRun)];
        const prompt = String(msg?.content || '').trim();
        if (!prompt) return;
        state.autoDraftConvId = null;
        handleSend(prompt, { parseSlash: false });
      });
    });

    container.querySelectorAll('[data-kickoff-edit]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const msg = msgs[Number(btn.dataset.kickoffEdit)];
        const prompt = String(msg?.content || '').trim();
        if (!prompt) return;
        state.draftText = prompt;
        state.autoDraftConvId = state.activeConvId;
        state.planningPanelOpen = false;
        render();
        const input = container.querySelector('#ag-textarea');
        if (input) {
          autoResizeTextarea(input);
          input.focus();
          input.setSelectionRange(input.value.length, input.value.length);
        }
      });
    });
    container.querySelectorAll('[data-plan-answer]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.workflowMode = 'plan';
        const md = msgs[Number(btn.dataset.planAnswer)]?.metadata;
        state.planEngine = md?.plan_engine === 'single' || md?.mode === 'plan_single' ? 'single' : 'multi';
        state.planningPanelOpen = false;
        render();
        const input = container.querySelector('#ag-textarea');
        if (input) {
          input.focus();
          input.placeholder = 'Trả lời ưu tiên / nhu cầu của bạn để tiếp tục chốt Plan...';
        }
      });
    });

    container.querySelectorAll('[data-plan-followup]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const msg = msgs[Number(btn.dataset.planFollowup)];
        state.workflowMode = 'plan';
        state.planEngine = msg?.metadata?.plan_engine === 'single' || msg?.metadata?.mode === 'plan_single' ? 'single' : 'multi';
        state.planningPanelOpen = false;
        render();
        const input = container.querySelector('#ag-textarea');
        if (input) {
          input.focus();
          input.placeholder = 'Nhập góp ý hoặc điểm muốn chỉnh sửa thêm trong Plan...';
        }
      });
    });

    container.querySelectorAll('[data-plan-run-goal]').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (state.isSending) return;
        const msg = msgs[Number(btn.dataset.planRunGoal)];
        if (!msg) return;
        state.planningPanelOpen = false;
        const goalPrompt = 'Triển khai toàn bộ kế hoạch đã chốt ở trên, chạy đầy đủ kiểm thử/xác minh và sửa đến khi đạt 100%.';
        if (typeof window.toast === 'function') {
          window.toast('🎯 Đang khởi chạy Goal Mode theo kế hoạch đã chốt...');
        }
        handleSend(goalPrompt, {
          goalConfigOverride: {
            max_iterations: Math.max(1, Number(state.goalConfig?.maxIterations || 5)),
            success_criteria: state.goalConfig?.successCriteria || 'Toàn bộ bước trong kế hoạch đã triển khai đầy đủ và kiểm thử pass 100%.',
            permission_mode: state.selectedMode === 'turbo' ? 'turbo' : 'auto',
            from_plan_id: msg.id,
          },
        });
      });
    });

    container.querySelectorAll('[data-goal-continue]').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (state.isSending) return;
        const msg = msgs[Number(btn.dataset.goalContinue)];
        const md = msg?.metadata || {};
        state.planningPanelOpen = false;
        const contPrompt = 'Tiếp tục hoàn thiện mọi hạng mục còn dang dở của Goal ở vòng trước, chạy kiểm thử xác minh và chốt hoàn tất 100%.';
        handleSend(contPrompt, {
          goalConfigOverride: {
            max_iterations: Math.max(1, Number(state.goalConfig?.maxIterations || 5)),
            from_plan_id: md.from_plan_id,
            success_criteria: String(md.success_criteria || state.goalConfig?.successCriteria || ''),
            permission_mode: state.selectedMode === 'turbo' ? 'turbo' : 'auto',
          },
        });
      });
    });

    container.querySelectorAll('[data-goal-chat]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.workflowMode = '';
        state.goalConfig.successCriteria = '';
        syncPersist();
        render();
        container.querySelector('#ag-textarea')?.focus();
      });
    });

    container.querySelectorAll('[data-plan-execute-reviewed]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        if (state.isSending || !state.activeConvId) return;
        const msg = msgs[Number(btn.dataset.planExecuteReviewed)];
        if (!msg?.id) return;
        const convId = state.activeConvId;
        state.isSending = true;
        state.isCancelling = false;
        state.streamText = '';
        state.streamThoughts = '';
        state.toolEvents = [];
        state.toolEventsExpanded = false;
        state.liveDetailsOpen = false;
        state.composerPopover = '';
        state.planningPanelOpen = false;
        state.workflowMode = 'plan';
        state.planEngine = 'multi';
        render();
        try {
          const { data } = await apiJson(`/api/conversations/${encodeURIComponent(convId)}/execute-plan`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              plan_message_id: msg.id,
              permission_mode: 'auto',
              live_cli: true,
              async: true,
            }),
          });
          if (state.activeConvId !== convId) return;
          if (data?.ok && data.async && data.job) {
            state.activeJob = data.job;
            state.runningJobsByConv.set(convId, {
              job_id: data.job.job_id,
              status: data.job.status || 'running',
              mode: 'planning',
              stage: data.job.stage || '',
            });
            render();
            connectJobStream(convId, data.job.job_id);
            return;
          }
          if (data?.ok) {
            await finalizeJobView(convId, { status: 'completed' });
            return;
          }
          throw new Error(data?.error || 'Không thể khởi chạy triển khai kế hoạch');
        } catch (err) {
          if (state.activeConvId === convId) {
            state.isSending = false;
            state.activeJob = null;
            render();
          }
          if (typeof window.toast === 'function') window.toast(`❌ ${err.message}`, 'var(--red)');
        }
      });
    });

    container.querySelectorAll('[data-plan-execute-turbo]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const more = btn.closest('details.ag-plan-more');
        if (more) more.open = false;
        if (state.isSending) return;
        const msg = msgs[Number(btn.dataset.planExecuteTurbo)];
        if (!msg) return;
        const fullPlan = String(msg.content || '').trim();
        const execCfg = msg.metadata?.plan_engine === 'single' || msg.metadata?.mode === 'plan_single' ? msg : state.planningConfig?.executor;
        if (execCfg?.adapter_id && verifiedAdapterIds.has(execCfg.adapter_id)) {
          state.selectedAdapter = execCfg.adapter_id;
          state.selectedModel = execCfg.model || '';
        }
        state.planningPanelOpen = false;
        const execPrompt = `Thực thi FULL QUYỀN (Turbo) toàn bộ Final Consensus Plan đã chốt trong cuộc hội thoại này, chạy đầy đủ test/verify và báo cáo chi tiết:\n\n${fullPlan}`;
        if (typeof window.toast === 'function') {
          window.toast('⚡ Đang triển khai Final Plan ở chế độ Full quyền (Turbo)...');
        }
        handleSend(execPrompt, { actionMode: 'turbo' });
      });
    });

    container.querySelectorAll('[data-plan-execute]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const more = btn.closest('details.ag-plan-more');
        if (more) more.open = false;
        const msg = msgs[Number(btn.dataset.planExecute)];
        if (!msg) return;
        const fullPlan = String(msg.content || '').trim();
        const execCfg = msg.metadata?.plan_engine === 'single' || msg.metadata?.mode === 'plan_single' ? msg : state.planningConfig?.executor;
        if (execCfg?.adapter_id && verifiedAdapterIds.has(execCfg.adapter_id)) {
          state.selectedAdapter = execCfg.adapter_id;
          state.selectedModel = execCfg.model || '';
        }
        state.workflowMode = '';
        state.selectedMode = 'auto';
        state.planningPanelOpen = false;
        state.draftText = `Implement theo Final Consensus Plan đã chốt trong cuộc hội thoại này:\n\n${fullPlan}`;
        render();
        const input = container.querySelector('#ag-textarea');
        if (input) {
          input.focus();
          autoResizeTextarea(input);
        }
        if (typeof window.toast === 'function') {
          window.toast('⚡ Đã chuyển sang chế độ Auto (giữ nguyên toàn bộ Plan) — kiểm tra hoặc chọn Turbo rồi bấm Enter để triển khai');
        }
      });
    });

    container.querySelectorAll('[data-exec-continue]').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (state.isSending) return;
        const msg = msgs[Number(btn.dataset.execContinue)];
        if (!msg) return;
        const md = msg.metadata || {};
        const execCfg = md.executor || state.planningConfig?.executor;
        if (execCfg?.adapter_id && verifiedAdapterIds.has(execCfg.adapter_id)) {
          state.selectedAdapter = execCfg.adapter_id;
          state.selectedModel = execCfg.model || '';
        }
        const feedback = String(md.remaining_feedback || msg.content || '').trim().slice(0, 8000);
        state.planningPanelOpen = false;
        const fixPrompt = `Khắc phục các điểm phản biện còn lại trong phạm vi Auto, chạy lại kiểm thử và báo cáo kết quả:\n\n${feedback}`;
        if (typeof window.toast === 'function') {
          window.toast('⚡ Đang tiếp tục sửa với Auto...');
        }
        handleSend(fixPrompt, { actionMode: 'auto' });
      });
    });

    // Retry only this turn with the chosen permission.
    container.querySelectorAll('[data-perm-retry-idx]').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (state.isSending) return;
        const msgIdx = Number(btn.dataset.permRetryIdx);
        const targetMode = btn.dataset.permRetryMode;
        if (!['review', 'auto', 'turbo'].includes(targetMode)) return;
        const msg = msgs[msgIdx];
        if (!msg) return;
        const md = msg.metadata || {};
        let retryText = '';
        if (msgIdx > 0) {
          for (let i = msgIdx - 1; i >= 0; i -= 1) {
            if (msgs[i]?.sender === 'human' && String(msgs[i]?.content || '').trim()) {
              retryText = String(msgs[i].content).trim();
              break;
            }
          }
        }
        retryText ||= String(md.retry_prompt || '').trim();
        state.planningPanelOpen = false;
        const modeLabel = CHAT_MODES[targetMode].short;
        if (retryText) {
          if (typeof window.toast === 'function') {
            window.toast(`Đang gửi lại yêu cầu ở chế độ ${modeLabel}...`);
          }
          handleSend(retryText, { actionMode: targetMode });
        } else {
          render();
          const input = container.querySelector('#ag-textarea');
          if (input) input.focus();
          if (typeof window.toast === 'function') {
            window.toast('Không tìm thấy tin nhắn gốc. Hãy chọn quyền và nhập lại yêu cầu.');
          }
        }
      });
    });

    container.querySelectorAll('[data-perm-copy-cmd]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const msg = msgs[Number(btn.dataset.permCopyCmd)];
        const cmds = Array.isArray(msg?.metadata?.denied_commands) ? msg.metadata.denied_commands : [];
        const txt = cmds.join('\n').trim();
        if (!txt) return;
        try {
          await navigator.clipboard.writeText(txt);
          if (typeof window.toast === 'function') window.toast('📋 Đã copy lệnh bị chặn');
        } catch (_) {}
      });
    });

    // Copy message & Copy code block buttons
    container.querySelectorAll('[data-copy-msg]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const more = btn.closest('details.ag-plan-more');
        if (more) more.open = false;
        const msg = msgs[Number(btn.dataset.copyMsg)];
        if (!msg) return;
        try {
          await navigator.clipboard.writeText(msg.content || '');
          if (typeof window.toast === 'function') window.toast('📋 Đã copy nội dung');
        } catch (_) {}
      });
    });

    shell?.querySelectorAll('.ag-code-copy').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const codeEl = btn.closest('.ag-code-wrap')?.querySelector('pre code');
        if (!codeEl) return;
        try {
          await navigator.clipboard.writeText(codeEl.textContent || '');
          const orig = btn.textContent;
          btn.textContent = 'Copied!';
          setTimeout(() => { btn.textContent = orig; }, 1400);
        } catch (_) {}
      });
    });
  }

  async function addAttachmentDataUrl(filename, dataUrl) {
    const cleanUrl = String(dataUrl || '').trim();
    if (!cleanUrl) return false;
    const approxBytes = Math.round((cleanUrl.length * 3) / 4);
    if (approxBytes > 6 * 1024 * 1024) {
      if (typeof window.toast === 'function') window.toast('⚠️ Ảnh đính kèm vượt giới hạn 6MB', 'var(--yellow)');
      return false;
    }
    const item = {
      filename: String(filename || `preview_${Date.now()}.png`).replace(/[^a-zA-Z0-9._-]+/g, '_').slice(0, 80),
      size_bytes: approxBytes,
      data_base64: cleanUrl,
      path: '',
      uploading: Boolean(state.activeConvId),
    };
    state.pendingAttachments.push(item);
    render();
    if (state.activeConvId) {
      try {
        const { data } = await apiJson(`/api/conversations/${encodeURIComponent(state.activeConvId)}/attachments`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ filename: item.filename, data_base64: cleanUrl }),
        });
        item.uploading = false;
        if (data?.ok && data.path) {
          item.path = data.path;
          item.data_base64 = '';
        } else {
          state.pendingAttachments = state.pendingAttachments.filter((a) => a !== item);
          if (typeof window.toast === 'function') window.toast(`❌ Upload ${item.filename}: ${data?.error || 'failed'}`, 'var(--red)');
          render();
          return false;
        }
        render();
      } catch (err) {
        item.uploading = false;
        state.pendingAttachments = state.pendingAttachments.filter((a) => a !== item);
        render();
        if (typeof window.toast === 'function') window.toast(`❌ ${err.message}`, 'var(--red)');
        return false;
      }
    }
    return true;
  }

  container._agApi = {
    insertPrompt(snippet, { focus = true, attachments = [] } = {}) {
      const add = String(snippet || '');
      if (Array.isArray(attachments) && attachments.length) {
        for (const att of attachments) {
          if (att && att.dataUrl) {
            addAttachmentDataUrl(att.filename || 'preview.png', att.dataUrl);
          }
        }
      }
      if (!add) return;
      const cur = state.draftText || container.querySelector('#ag-textarea')?.value || '';
      const sep = cur && !cur.endsWith('\n') && !cur.endsWith(' ') ? '\n\n' : '';
      state.draftText = `${cur}${sep}${add}`;
      const ta = container.querySelector('#ag-textarea');
      if (ta) {
        ta.value = state.draftText;
        autoResizeTextarea(ta);
        if (focus) {
          ta.focus();
          ta.selectionStart = ta.selectionEnd = ta.value.length;
        }
      } else {
        render();
      }
    },
    async addAttachmentDataUrl(filename, dataUrl) {
      return addAttachmentDataUrl(filename, dataUrl);
    },
    async sendPrompt(text, { attachments = [] } = {}) {
      const generation = state.viewGeneration;
      const clean = String(text || '').trim();
      if (Array.isArray(attachments) && attachments.length) {
        for (const att of attachments) {
          if (att && att.dataUrl) {
            if (!await addAttachmentDataUrl(att.filename || 'preview.png', att.dataUrl) || generation !== state.viewGeneration) return;
          }
        }
      }
      if (!clean && !state.pendingAttachments.length) return;
      await handleSend(clean);
    },
    newChat({ planning = false } = {}) {
      startNewConv(fixedProjectSlug || state.selectedProject, { planning });
    },
    toggleThreads() {
      if (workspaceDock) {
        state.dockViewAll = !state.dockViewAll;
        render();
        return;
      }
      state.threadsCollapsed = !state.threadsCollapsed;
      render();
    },
    setAdapter(adapterId) {
      if (!adapterId || !verifiedAdapterIds.has(adapterId)) return;
      state.selectedAdapter = adapterId;
      _UI_PERSIST.selectedAdapter = adapterId;
      restoreModelForCurrentAdapter();
      state.dockPopover = '';
      render();
    },
    refreshActiveFile() {
      if (!workspaceDock || state.disposed) return;
      const af = typeof getActiveFile === 'function' ? getActiveFile() : '';
      const envLeft = container.querySelector('.ag-dock-env-left');
      if (!envLeft) return;
      const existing = envLeft.querySelector('#ag-dock-active-file');
      if (!af) {
        existing?.remove();
        return;
      }
      if (existing) {
        existing.dataset.activeFile = af;
        existing.title = `Chèn @${af} vào câu hỏi`;
        const sp = existing.querySelector('span');
        if (sp) sp.textContent = af.split('/').pop();
      } else {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'ag-dock-file-chip';
        btn.id = 'ag-dock-active-file';
        btn.dataset.activeFile = af;
        btn.title = `Chèn @${af} vào câu hỏi`;
        btn.innerHTML = `<span>${esc(af.split('/').pop())}</span>`;
        btn.addEventListener('click', () => {
          const curAf = btn.dataset.activeFile || (typeof getActiveFile === 'function' ? getActiveFile() : '');
          if (curAf) container._agApi?.insertPrompt(`@${curAf}`);
        });
        envLeft.appendChild(btn);
      }
    },
    getActiveConvId() {
      return state.activeConvId;
    },
    isAlive() {
      return !state.disposed && container.isConnected;
    },
    showDashboard({ project = null } = {}) {
      startNewConv(project || null, { planning: false });
      refreshDashboardData({ silent: true });
    },
    refreshDashboard({ silent = true } = {}) {
      return refreshDashboardData({ silent });
    },
  };

  // Initial load of active conversation detail (if any)
  const normalizedInitialDraft = String(initialDraft || '').trim();
  let shouldFocusDraft = false;
  if (state.activeConvId) {
    await loadDetail(state.activeConvId);
    if (isStaleMount()) return;
    const loadedMsgs = state.activeDetail?.messages || [];
    const loadedHasTurns = loadedMsgs.some((m) => m?.sender === 'human' || m?.sender === 'agent');
    if (normalizedInitialDraft && state.activeConvId === requestedConvId && !loadedHasTurns) {
      state.draftText = normalizedInitialDraft;
      state.autoDraftConvId = state.activeConvId;
      shouldFocusDraft = true;
    } else if (state.autoDraftConvId === state.activeConvId && state.draftText.trim()) {
      shouldFocusDraft = true;
    }
  }
  render();
  if (shouldFocusDraft) {
    const ta = container.querySelector('#ag-textarea');
    if (ta) {
      autoResizeTextarea(ta);
      ta.focus();
      ta.setSelectionRange(ta.value.length, ta.value.length);
    }
  }
}

if (typeof window !== 'undefined') {
  window.sfRenderMarkdown = renderMarkdown;
}
