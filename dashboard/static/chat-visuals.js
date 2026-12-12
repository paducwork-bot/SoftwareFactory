// SoftwareFactory Visual Chat Engine — Declarative Charts, Rich Tables & Executive Slide Decks
// Zero external dependencies · Strict HTML escaping · Light & Dark theme token native

const VISUAL_FENCE_LANGS = new Set([
  'sf-viz',
  'sf-slide',
  'sf-report',
  'sf-deck',
  'sf-chart',
  'sf-table',
  'sf-kpi',
]);

const TONE_MAP = {
  accent: 'accent',
  blue: 'accent',
  primary: 'accent',
  info: 'cyan',
  cyan: 'cyan',
  teal: 'cyan',
  green: 'green',
  ok: 'green',
  pass: 'green',
  passed: 'green',
  success: 'green',
  healthy: 'green',
  active: 'green',
  done: 'green',
  yellow: 'yellow',
  warn: 'yellow',
  warning: 'yellow',
  med: 'yellow',
  medium: 'yellow',
  paused: 'yellow',
  amber: 'yellow',
  orange: 'orange',
  red: 'red',
  err: 'red',
  error: 'red',
  fail: 'red',
  failed: 'red',
  danger: 'red',
  high: 'red',
  critical: 'red',
  purple: 'purple',
  violet: 'purple',
  archived: 'purple',
  neutral: 'neutral',
  muted: 'neutral',
  low: 'neutral',
  pending: 'neutral',
  idle: 'neutral',
  gray: 'neutral',
};

const PALETTE_CYCLE = ['accent', 'cyan', 'green', 'purple', 'orange', 'yellow', 'red'];

const TONE_COLOR_VAR = {
  accent: 'var(--accent)',
  green: 'var(--green)',
  yellow: 'var(--yellow)',
  red: 'var(--red)',
  purple: 'var(--purple)',
  cyan: 'var(--cyan)',
  orange: 'var(--orange)',
  neutral: 'var(--ag-text-muted, var(--muted))',
};

const VIZ_ICONS = {
  expand: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/></svg>',
  code: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/></svg>',
  copy: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>',
  close: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>',
  chevLeft: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 18 9 12 15 6"/></svg>',
  chevRight: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg>',
  slides: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/></svg>',
  spark: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9L12 3z"/></svg>',
};

// In-memory store keyed by visual card ID for safe Fullscreen Slide modal & Copy JSON
const _SPEC_STORE = new Map();
let _vizUidCounter = 0;

function nextVizId() {
  _vizUidCounter += 1;
  return `sfviz-${_vizUidCounter}`;
}

function storeSpec(id, payload) {
  _SPEC_STORE.set(id, payload);
  // Bounded memory: prune oldest entries if very long session
  if (_SPEC_STORE.size > 240) {
    const firstKey = _SPEC_STORE.keys().next().value;
    if (firstKey) _SPEC_STORE.delete(firstKey);
  }
}

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function normTone(raw, fallback = 'accent') {
  const key = String(raw || '').trim().toLowerCase();
  return TONE_MAP[key] || fallback;
}

function toneVar(tone) {
  return TONE_COLOR_VAR[normTone(tone)] || TONE_COLOR_VAR.accent;
}

function cycleTone(idx) {
  return PALETTE_CYCLE[idx % PALETTE_CYCLE.length];
}

function toNum(v, fallback = 0) {
  if (typeof v === 'number' && Number.isFinite(v)) return v;
  const cleaned = String(v ?? '').replace(/,/g, '').replace(/[^\d.+-]/g, '');
  const n = Number(cleaned);
  return Number.isFinite(n) ? n : fallback;
}

function fmtNum(n, unit = '') {
  if (!Number.isFinite(n)) return '—';
  const abs = Math.abs(n);
  let txt;
  if (Number.isInteger(n)) {
    txt = n.toLocaleString('en-US');
  } else if (abs >= 100) {
    txt = n.toFixed(1).replace(/\.0$/, '');
  } else {
    txt = n.toFixed(2).replace(/\.?0+$/, '');
  }
  return unit ? `${txt}${unit.startsWith('%') ? '' : ' '}${unit}` : txt;
}

function clamp(n, lo, hi) {
  return Math.max(lo, Math.min(hi, n));
}

export function isVisualFenceLang(lang) {
  return VISUAL_FENCE_LANGS.has(String(lang || '').trim().toLowerCase());
}

/**
 * Tolerant JSON parser for LLM-generated declarative visual specs.
 * Gently strips trailing commas and JS line comments outside string literals.
 */
export function parseVisualSpec(rawCode) {
  const src = String(rawCode ?? '').trim();
  if (!src) return null;
  try {
    const parsed = JSON.parse(src);
    return parsed && typeof parsed === 'object' ? parsed : null;
  } catch (_) {
    // Attempt safe minor cleanup: smart quotes, single-line comments, trailing commas
    let cleaned = src
      .replace(/[\u201C\u201D]/g, '"')
      .replace(/^\s*\/\/.*$/gm, '')
      .replace(/,\s*([}\]])/g, '$1')
      .trim();
    // Extract first balanced JSON object if extra prose leaked around it
    if (!cleaned.startsWith('{') && !cleaned.startsWith('[')) {
      const start = cleaned.indexOf('{');
      const end = cleaned.lastIndexOf('}');
      if (start >= 0 && end > start) {
        cleaned = cleaned.slice(start, end + 1);
      }
    }
    try {
      const parsed = JSON.parse(cleaned);
      return parsed && typeof parsed === 'object' ? parsed : null;
    } catch (_err) {
      return null;
    }
  }
}

function inferWidgetType(spec, fenceLang = '') {
  if (!spec || typeof spec !== 'object') return 'unknown';
  const rawType = String(spec.type || spec.kind || '').trim().toLowerCase();
  if (rawType) {
    if (rawType === 'slides' || rawType === 'deck' || rawType === 'presentation') return 'deck';
    if (rawType === 'slide' || rawType === 'report' || rawType === 'dashboard' || rawType === 'brief') return 'slide';
    if (rawType === 'kpi' || rawType === 'kpis' || rawType === 'metrics' || rawType === 'stats') return 'kpi';
    if (rawType === 'bar' || rawType === 'bars' || rawType === 'hbar' || rawType === 'column' || rawType === 'columns' || rawType === 'stacked_bar') return 'bar';
    if (rawType === 'donut' || rawType === 'pie' || rawType === 'ring') return 'donut';
    if (rawType === 'line' || rawType === 'area' || rawType === 'trend' || rawType === 'sparkline') return 'line';
    if (rawType === 'table' || rawType === 'grid' || rawType === 'matrix') return 'table';
    if (rawType === 'callout' || rawType === 'alert' || rawType === 'summary' || rawType === 'note') return 'callout';
    if (rawType === 'timeline' || rawType === 'steps' || rawType === 'roadmap') return 'timeline';
    if (rawType === 'comparison' || rawType === 'compare' || rawType === 'options' || rawType === 'cards') return 'comparison';
  }
  if (Array.isArray(spec.slides)) return 'deck';
  if (Array.isArray(spec.blocks) || Array.isArray(spec.widgets) || Array.isArray(spec.sections)) return 'slide';
  if (Array.isArray(spec.columns) && Array.isArray(spec.rows)) return 'table';
  if (fenceLang === 'sf-kpi') return 'kpi';
  if (fenceLang === 'sf-table') return 'table';
  if (fenceLang === 'sf-deck') return 'deck';
  if (fenceLang === 'sf-slide' || fenceLang === 'sf-report') return 'slide';
  if (Array.isArray(spec.series) && Array.isArray(spec.labels)) return 'line';
  if (Array.isArray(spec.slices)) return 'donut';
  if (Array.isArray(spec.items)) {
    const first = spec.items[0] || {};
    if ('delta' in first || 'unit' in first && !('max' in first)) return 'kpi';
    if ('status' in first && ('desc' in first || 'meta' in first)) return 'timeline';
    if ('pros' in first || 'cons' in first || 'recommended' in first) return 'comparison';
    return 'bar';
  }
  if (spec.text || Array.isArray(spec.bullets)) return 'callout';
  return 'unknown';
}

/* ==========================================================================
   Individual Widget Renderers
   ========================================================================== */

function renderWidgetHeader(spec, extraRight = '') {
  const title = String(spec.title || '').trim();
  const subtitle = String(spec.subtitle || spec.caption || '').trim();
  const badge = String(spec.badge || '').trim();
  const badgeTone = normTone(spec.badgeTone || spec.tone, 'neutral');
  if (!title && !subtitle && !badge && !extraRight) return '';
  return `
    <div class="sf-w-head">
      <div class="sf-w-head-main">
        ${title ? `<h4 class="sf-w-title">${esc(title)}</h4>` : ''}
        ${subtitle ? `<div class="sf-w-sub">${esc(subtitle)}</div>` : ''}
      </div>
      <div class="sf-w-head-right">
        ${badge ? `<span class="sf-pill is-${badgeTone}">${esc(badge)}</span>` : ''}
        ${extraRight}
      </div>
    </div>
  `;
}

function renderKpiWidget(spec) {
  const items = Array.isArray(spec.items) ? spec.items
    : Array.isArray(spec.metrics) ? spec.metrics
    : Array.isArray(spec.cards) ? spec.cards
    : [];
  if (!items.length) return '';

  const colsClass = items.length >= 4 ? 'is-4' : items.length === 3 ? 'is-3' : items.length === 2 ? 'is-2' : 'is-1';
  const cardsHtml = items.slice(0, 8).map((it, idx) => {
    const tone = normTone(it.tone || it.status || it.color, cycleTone(idx));
    const valStr = it.value !== undefined && it.value !== null ? String(it.value) : '—';
    const unitStr = it.unit ? String(it.unit) : '';
    const delta = it.delta !== undefined && it.delta !== null ? String(it.delta).trim() : '';
    const deltaTone = it.deltaTone
      ? normTone(it.deltaTone, 'neutral')
      : delta.startsWith('+') ? 'green'
      : delta.startsWith('-') ? 'red'
      : 'neutral';
    const badge = it.badge ? String(it.badge) : '';
    const note = it.note || it.sub || it.detail || '';
    const hasProgress = typeof it.progress === 'number' && Number.isFinite(it.progress);
    const pct = hasProgress ? clamp(it.progress, 0, 100) : 0;

    return `
      <div class="sf-kpi-card is-${tone}">
        <div class="sf-kpi-top">
          <span class="sf-kpi-label">${esc(it.label || it.name || `Metric ${idx + 1}`)}</span>
          ${badge ? `<span class="sf-pill is-${tone}">${esc(badge)}</span>` : ''}
        </div>
        <div class="sf-kpi-val-row">
          <span class="sf-kpi-val">${esc(valStr)}</span>
          ${unitStr ? `<span class="sf-kpi-unit">${esc(unitStr)}</span>` : ''}
          ${delta ? `<span class="sf-kpi-delta is-${deltaTone}">${esc(delta)}</span>` : ''}
        </div>
        ${hasProgress ? `
          <div class="sf-mini-bar" aria-label="${pct}%">
            <div class="sf-mini-bar-fill is-${tone}" style="width:${pct}%"></div>
          </div>
        ` : ''}
        ${note ? `<div class="sf-kpi-note">${esc(note)}</div>` : ''}
      </div>
    `;
  }).join('');

  return `
    <div class="sf-widget sf-widget-kpi">
      ${renderWidgetHeader(spec)}
      <div class="sf-kpi-grid ${colsClass}">${cardsHtml}</div>
    </div>
  `;
}

function renderVerticalBarSvg(items, spec) {
  const unit = String(spec.unit || '');
  const nums = items.map((it) => Math.max(0, toNum(it.value ?? it.val ?? 0, 0)));
  const targetVal = spec.target !== undefined && spec.target !== null ? toNum(spec.target, NaN) : NaN;
  const maxCandidate = Math.max(
    spec.max !== undefined ? toNum(spec.max, 0) : 0,
    ...nums,
    Number.isFinite(targetVal) ? targetVal : 0,
    1,
  );
  // Nice rounded upper bound
  const mag = Math.pow(10, Math.floor(Math.log10(maxCandidate)));
  const niceMax = spec.max !== undefined ? maxCandidate : Math.ceil((maxCandidate * 1.12) / (mag / 2)) * (mag / 2);

  const count = items.length;
  const W = Math.max(460, Math.min(820, count * 64 + 84));
  const H = 236;
  const padL = 46;
  const padR = 16;
  const padT = 24;
  const padB = 48;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const slotW = plotW / Math.max(1, count);
  const barW = Math.max(14, Math.min(44, slotW * 0.56));

  const gridLines = [0, 0.25, 0.5, 0.75, 1].map((frac) => {
    const y = padT + plotH * (1 - frac);
    const val = niceMax * frac;
    return `
      <line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" class="sf-svg-grid"/>
      <text x="${padL - 8}" y="${(y + 3.5).toFixed(1)}" text-anchor="end" class="sf-svg-axis">${esc(fmtNum(val))}</text>
    `;
  }).join('');

  let targetSvg = '';
  if (Number.isFinite(targetVal) && targetVal >= 0 && targetVal <= niceMax) {
    const ty = padT + plotH * (1 - targetVal / niceMax);
    targetSvg = `
      <line x1="${padL}" y1="${ty.toFixed(1)}" x2="${W - padR}" y2="${ty.toFixed(1)}" class="sf-svg-target"/>
      <text x="${W - padR}" y="${(ty - 4).toFixed(1)}" text-anchor="end" class="sf-svg-target-lbl">${esc(spec.targetLabel || `Target ${fmtNum(targetVal, unit)}`)}</text>
    `;
  }

  const barsSvg = items.map((it, idx) => {
    const val = nums[idx];
    const ratio = clamp(val / niceMax, 0, 1);
    const bh = Math.max(val > 0 ? 3 : 0, ratio * plotH);
    const cx = padL + slotW * idx + slotW / 2;
    const x = cx - barW / 2;
    const y = padT + plotH - bh;
    const tone = normTone(it.tone || it.status || it.color, spec.tone ? normTone(spec.tone) : cycleTone(idx));
    const lbl = String(it.label || it.name || `#${idx + 1}`);
    const shortLbl = lbl.length > 14 ? `${lbl.slice(0, 13)}…` : lbl;
    const displayVal = it.display || fmtNum(val, unit);
    const readout = `${lbl}: ${displayVal}${it.sub ? ` (${it.sub})` : ''}`;

    return `
      <g class="sf-svg-bar-grp" data-sf-chart-pt="${esc(readout)}" tabindex="0">
        <rect x="${(cx - slotW / 2 + 2).toFixed(1)}" y="${padT}" width="${Math.max(4, slotW - 4).toFixed(1)}" height="${plotH}" class="sf-svg-hit"/>
        <rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${bh.toFixed(1)}" rx="5" fill="${toneVar(tone)}" class="sf-svg-bar"/>
        <text x="${cx.toFixed(1)}" y="${Math.max(12, y - 6).toFixed(1)}" text-anchor="middle" class="sf-svg-val">${esc(displayVal)}</text>
        <text x="${cx.toFixed(1)}" y="${(padT + plotH + 18).toFixed(1)}" text-anchor="middle" class="sf-svg-xlabel">${esc(shortLbl)}</text>
        <title>${esc(readout)}</title>
      </g>
    `;
  }).join('');

  return `
    <div class="sf-svg-wrap" data-sf-chart-box>
      <svg viewBox="0 0 ${W} ${H}" class="sf-svg-chart" role="img" aria-label="${esc(spec.title || 'Column chart')}">
        ${gridLines}
        ${targetSvg}
        ${barsSvg}
      </svg>
      <div class="sf-chart-readout" data-sf-chart-readout>Di chuột vào cột để xem chi tiết</div>
    </div>
  `;
}

function renderBarWidget(spec) {
  const rawType = String(spec.type || '').trim().toLowerCase();
  const items = Array.isArray(spec.items) ? spec.items
    : Array.isArray(spec.data) ? spec.data
    : [];
  if (!items.length) return '';

  const orientation = String(spec.orientation || (rawType === 'column' || rawType === 'columns' ? 'vertical' : 'horizontal')).toLowerCase();
  const unit = String(spec.unit || '');

  if (orientation === 'vertical' && !items.some((it) => Array.isArray(it.segments))) {
    return `
      <div class="sf-widget sf-widget-bar">
        ${renderWidgetHeader(spec)}
        ${renderVerticalBarSvg(items.slice(0, 16), spec)}
      </div>
    `;
  }

  // Horizontal bar (supports both single-value and stacked multi-segment rows!)
  const totals = items.map((it) => {
    if (Array.isArray(it.segments) && it.segments.length) {
      return it.segments.reduce((acc, s) => acc + Math.max(0, toNum(s.value, 0)), 0);
    }
    return Math.max(0, toNum(it.value ?? it.val ?? 0, 0));
  });
  const maxVal = Math.max(spec.max !== undefined ? toNum(spec.max, 0) : 0, ...totals, 1);

  // Collect legend for stacked bars
  const segLegend = [];
  const seenSeg = new Set();
  items.forEach((it) => {
    if (!Array.isArray(it.segments)) return;
    it.segments.forEach((s, si) => {
      const k = String(s.label || s.name || `Part ${si + 1}`);
      if (!seenSeg.has(k)) {
        seenSeg.add(k);
        segLegend.push({ label: k, tone: normTone(s.tone || s.color, cycleTone(si)) });
      }
    });
  });

  const rowsHtml = items.slice(0, 18).map((it, idx) => {
    const label = String(it.label || it.name || `Item ${idx + 1}`);
    const sub = it.sub || it.detail || '';
    const badge = it.badge ? String(it.badge) : '';
    const tone = normTone(it.tone || it.status || it.color, spec.tone ? normTone(spec.tone) : cycleTone(idx));

    if (Array.isArray(it.segments) && it.segments.length) {
      const rowTotal = totals[idx];
      const segsHtml = it.segments.map((s, si) => {
        const sv = Math.max(0, toNum(s.value, 0));
        const sw = clamp((sv / maxVal) * 100, 0, 100);
        const st = normTone(s.tone || s.color, cycleTone(si));
        return `<div class="sf-hbar-seg is-${st}" style="width:${sw.toFixed(2)}%" title="${esc(`${s.label || ''}: ${fmtNum(sv, unit)}`)}"></div>`;
      }).join('');
      return `
        <div class="sf-hbar-row">
          <div class="sf-hbar-meta">
            <span class="sf-hbar-label" title="${esc(label)}">${esc(label)}</span>
            ${sub ? `<span class="sf-hbar-sub">${esc(sub)}</span>` : ''}
            <span class="sf-hbar-val">${esc(it.display || fmtNum(rowTotal, unit))}</span>
          </div>
          <div class="sf-hbar-track is-stacked">${segsHtml}</div>
        </div>
      `;
    }

    const val = totals[idx];
    const rowMax = it.max !== undefined ? Math.max(1, toNum(it.max, maxVal)) : maxVal;
    const pct = clamp((val / rowMax) * 100, 0, 100);
    const valTxt = it.display || fmtNum(val, it.unit || unit);

    return `
      <div class="sf-hbar-row">
        <div class="sf-hbar-meta">
          <span class="sf-hbar-label" title="${esc(label)}">${esc(label)}</span>
          ${sub ? `<span class="sf-hbar-sub">${esc(sub)}</span>` : ''}
          <span class="sf-hbar-right">
            ${badge ? `<span class="sf-pill is-${tone}">${esc(badge)}</span>` : ''}
            <span class="sf-hbar-val">${esc(valTxt)}</span>
          </span>
        </div>
        <div class="sf-hbar-track">
          <div class="sf-hbar-fill is-${tone}" style="width:${pct.toFixed(2)}%"></div>
        </div>
      </div>
    `;
  }).join('');

  const legendHtml = segLegend.length ? `
    <div class="sf-legend-inline">
      ${segLegend.map((l) => `<span class="sf-legend-chip"><span class="sf-dot is-${l.tone}"></span>${esc(l.label)}</span>`).join('')}
    </div>
  ` : '';

  return `
    <div class="sf-widget sf-widget-bar">
      ${renderWidgetHeader(spec)}
      ${legendHtml}
      <div class="sf-hbar-list">${rowsHtml}</div>
    </div>
  `;
}

function renderDonutWidget(spec) {
  const rawType = String(spec.type || '').trim().toLowerCase();
  const isPie = rawType === 'pie';
  const items = Array.isArray(spec.items) ? spec.items
    : Array.isArray(spec.slices) ? spec.slices
    : Array.isArray(spec.data) ? spec.data
    : [];
  const clean = items
    .map((it, idx) => ({
      label: String(it.label || it.name || `Nhóm ${idx + 1}`),
      value: Math.max(0, toNum(it.value ?? it.val ?? 0, 0)),
      tone: normTone(it.tone || it.status || it.color, cycleTone(idx)),
      note: it.note || it.sub || '',
    }))
    .filter((it) => it.value > 0);

  if (!clean.length) return '';

  const total = clean.reduce((a, b) => a + b.value, 0) || 1;
  const unit = String(spec.unit || '');
  const centerVal = spec.centerValue !== undefined ? String(spec.centerValue) : fmtNum(total, unit);
  const centerLbl = String(spec.centerLabel || 'Tổng');

  const size = 168;
  const cx = size / 2;
  const cy = size / 2;
  const r = isPie ? 40 : 58;
  const strokeW = isPie ? 78 : 22;
  const circ = 2 * Math.PI * r;

  let offset = 0;
  const gapPx = clean.length > 1 && !isPie ? 2.2 : 0;

  const slicesSvg = clean.map((it, idx) => {
    const frac = it.value / total;
    const rawLen = frac * circ;
    const drawLen = Math.max(1.5, rawLen - gapPx);
    const dashOffset = -offset;
    offset += rawLen;
    const pctStr = `${Math.round(frac * 100)}%`;
    return `
      <circle
        cx="${cx}" cy="${cy}" r="${r}"
        fill="none"
        stroke="${toneVar(it.tone)}"
        stroke-width="${strokeW}"
        stroke-dasharray="${drawLen.toFixed(2)} ${(circ - drawLen).toFixed(2)}"
        stroke-dashoffset="${dashOffset.toFixed(2)}"
        transform="rotate(-90 ${cx} ${cy})"
        class="sf-donut-arc"
        data-sf-donut-idx="${idx}"
        data-sf-donut-val="${esc(fmtNum(it.value, unit))}"
        data-sf-donut-lbl="${esc(`${it.label} (${pctStr})`)}"
      >
        <title>${esc(`${it.label}: ${fmtNum(it.value, unit)} (${pctStr})`)}</title>
      </circle>
    `;
  }).join('');

  const legendHtml = clean.map((it, idx) => {
    const pct = Math.round((it.value / total) * 100);
    return `
      <div
        class="sf-donut-leg-row"
        data-sf-donut-idx="${idx}"
        data-sf-donut-val="${esc(fmtNum(it.value, unit))}"
        data-sf-donut-lbl="${esc(`${it.label} (${pct}%)`)}"
      >
        <span class="sf-dot is-${it.tone}"></span>
        <span class="sf-donut-leg-lbl" title="${esc(it.label)}">${esc(it.label)}</span>
        <span class="sf-donut-leg-val">${esc(fmtNum(it.value, unit))}</span>
        <span class="sf-donut-leg-pct">${pct}%</span>
      </div>
    `;
  }).join('');

  return `
    <div class="sf-widget sf-widget-donut" data-sf-donut-box data-default-val="${esc(centerVal)}" data-default-lbl="${esc(centerLbl)}">
      ${renderWidgetHeader(spec)}
      <div class="sf-donut-layout">
        <div class="sf-donut-stage">
          <svg viewBox="0 0 ${size} ${size}" class="sf-donut-svg" role="img" aria-label="${esc(spec.title || 'Donut chart')}">
            <circle cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="var(--ag-border)" stroke-width="${isPie ? 1 : strokeW}" opacity="0.45"/>
            ${slicesSvg}
          </svg>
          ${isPie ? '' : `
            <div class="sf-donut-center">
              <div class="sf-donut-cval" data-sf-donut-cval>${esc(centerVal)}</div>
              <div class="sf-donut-clbl" data-sf-donut-clbl>${esc(centerLbl)}</div>
            </div>
          `}
        </div>
        <div class="sf-donut-legend">${legendHtml}</div>
      </div>
    </div>
  `;
}

function renderLineWidget(spec) {
  const rawType = String(spec.type || '').trim().toLowerCase();
  const isArea = rawType === 'area' || Boolean(spec.area);
  const unit = String(spec.unit || '');

  let labels = Array.isArray(spec.labels) ? spec.labels.map(String)
    : Array.isArray(spec.x) ? spec.x.map(String)
    : [];
  let series = [];

  if (Array.isArray(spec.series) && spec.series.length) {
    series = spec.series.map((s, idx) => ({
      name: String(s.name || s.label || `Series ${idx + 1}`),
      tone: normTone(s.tone || s.color, cycleTone(idx)),
      values: (Array.isArray(s.values) ? s.values : Array.isArray(s.data) ? s.data : []).map((v) => toNum(v, 0)),
    })).filter((s) => s.values.length > 0);
  } else if (Array.isArray(spec.items) && spec.items.length) {
    labels = spec.items.map((it, i) => String(it.label || it.x || `#${i + 1}`));
    series = [{
      name: String(spec.seriesName || spec.title || 'Giá trị'),
      tone: normTone(spec.tone, 'accent'),
      values: spec.items.map((it) => toNum(it.value ?? it.y ?? 0, 0)),
    }];
  }

  if (!series.length) return '';
  const maxLen = Math.max(...series.map((s) => s.values.length));
  if (labels.length < maxLen) {
    for (let i = labels.length; i < maxLen; i += 1) labels.push(`#${i + 1}`);
  }

  const allVals = series.flatMap((s) => s.values);
  const minRaw = spec.min !== undefined ? toNum(spec.min, 0) : Math.min(0, ...allVals);
  const maxRaw = spec.max !== undefined ? toNum(spec.max, 1) : Math.max(...allVals, minRaw + 1);
  const span = Math.max(1e-6, maxRaw - minRaw);

  const W = 580;
  const H = 224;
  const padL = 48;
  const padR = 18;
  const padT = 20;
  const padB = 42;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const xAt = (i) => maxLen <= 1 ? padL + plotW / 2 : padL + (i / (maxLen - 1)) * plotW;
  const yAt = (v) => padT + plotH * (1 - (v - minRaw) / span);

  const gridLines = [0, 0.25, 0.5, 0.75, 1].map((frac) => {
    const y = padT + plotH * (1 - frac);
    const val = minRaw + span * frac;
    return `
      <line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" class="sf-svg-grid"/>
      <text x="${padL - 8}" y="${(y + 3.5).toFixed(1)}" text-anchor="end" class="sf-svg-axis">${esc(fmtNum(val))}</text>
    `;
  }).join('');

  // Show at most 8 x-axis ticks to avoid label overlap
  const step = Math.max(1, Math.ceil(maxLen / 8));
  const xTicks = labels.map((lbl, i) => {
    if (i % step !== 0 && i !== maxLen - 1) return '';
    const short = lbl.length > 11 ? `${lbl.slice(0, 10)}…` : lbl;
    return `<text x="${xAt(i).toFixed(1)}" y="${(padT + plotH + 20).toFixed(1)}" text-anchor="middle" class="sf-svg-xlabel">${esc(short)}</text>`;
  }).join('');

  const pathsSvg = series.map((s) => {
    const pts = s.values.map((v, i) => [xAt(i), yAt(v), v, labels[i] || `#${i + 1}`]);
    const polyPts = pts.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(' ');
    const areaPath = (isArea || series.length === 1) && pts.length > 1
      ? `<polygon points="${pts[0][0].toFixed(1)},${(padT + plotH).toFixed(1)} ${polyPts} ${pts[pts.length - 1][0].toFixed(1)},${(padT + plotH).toFixed(1)}" fill="${toneVar(s.tone)}" opacity="0.11"/>`
      : '';
    const dots = pts.map(([x, y, v, xl]) => {
      const readout = `${xl} · ${s.name}: ${fmtNum(v, unit)}`;
      return `
        <g class="sf-svg-pt" data-sf-chart-pt="${esc(readout)}" tabindex="0">
          <circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="10" fill="transparent"/>
          <circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="3.6" fill="var(--ag-canvas)" stroke="${toneVar(s.tone)}" stroke-width="2.2" class="sf-svg-dot"/>
          <title>${esc(readout)}</title>
        </g>
      `;
    }).join('');
    return `
      ${areaPath}
      <polyline points="${polyPts}" fill="none" stroke="${toneVar(s.tone)}" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round"/>
      ${dots}
    `;
  }).join('');

  const legendHtml = series.length > 1 ? `
    <div class="sf-legend-inline">
      ${series.map((s) => `<span class="sf-legend-chip"><span class="sf-dot is-${s.tone}"></span>${esc(s.name)}</span>`).join('')}
    </div>
  ` : '';

  return `
    <div class="sf-widget sf-widget-line">
      ${renderWidgetHeader(spec)}
      ${legendHtml}
      <div class="sf-svg-wrap" data-sf-chart-box>
        <svg viewBox="0 0 ${W} ${H}" class="sf-svg-chart" role="img" aria-label="${esc(spec.title || 'Line chart')}">
          ${gridLines}
          ${xTicks}
          ${pathsSvg}
        </svg>
        <div class="sf-chart-readout" data-sf-chart-readout>Di chuột vào điểm dữ liệu để xem giá trị</div>
      </div>
    </div>
  `;
}

function autoDetectCellTone(text) {
  const k = String(text || '').trim().toLowerCase();
  if (!k || k.length > 24) return '';
  if (['ok', 'healthy', 'pass', 'passed', 'active', 'done', 'verified', 'clean', 'normal', 'low risk'].includes(k)) return 'green';
  if (['warn', 'warning', 'med', 'medium', 'paused', 'stale', 'dirty', 'pending', 'unverified'].includes(k)) return 'yellow';
  if (['err', 'error', 'fail', 'failed', 'critical', 'high', 'blocked', 'danger', 'leak', 'leaks'].includes(k)) return 'red';
  if (['info', 'low', 'archived', 'idle', 'draft'].includes(k)) return 'neutral';
  return '';
}

function renderTableCell(rawCell, colSpec) {
  const colType = String(colSpec?.type || '').toLowerCase();

  // Structured cell object: { text, badge, tone, bar, max, unit, sub, mono }
  if (rawCell && typeof rawCell === 'object' && !Array.isArray(rawCell)) {
    const tone = normTone(rawCell.tone || rawCell.status || rawCell.color, autoDetectCellTone(rawCell.badge || rawCell.text) || 'neutral');
    const txt = rawCell.text !== undefined ? String(rawCell.text) : (rawCell.value !== undefined ? String(rawCell.value) : '');
    const sortVal = rawCell.sortValue !== undefined ? rawCell.sortValue : (typeof rawCell.value === 'number' ? rawCell.value : (typeof rawCell.bar === 'number' ? rawCell.bar : txt));

    let inner = '';
    if (typeof rawCell.bar === 'number' && Number.isFinite(rawCell.bar)) {
      const max = rawCell.max ? Math.max(1, toNum(rawCell.max, 100)) : 100;
      const pct = clamp((rawCell.bar / max) * 100, 0, 100);
      const barTone = normTone(rawCell.tone || rawCell.status, pct >= 85 ? 'green' : pct >= 60 ? 'yellow' : 'red');
      inner = `
        <div class="sf-cell-bar-wrap">
          <div class="sf-mini-bar"><div class="sf-mini-bar-fill is-${barTone}" style="width:${pct.toFixed(1)}%"></div></div>
          <span class="sf-cell-num">${esc(txt || `${Math.round(rawCell.bar)}/${max}`)}</span>
        </div>
      `;
    } else if (rawCell.badge) {
      inner = `<span class="sf-pill is-${tone}">${esc(rawCell.badge)}</span>${txt ? `<span class="sf-cell-after">${esc(txt)}</span>` : ''}`;
    } else if (colType === 'badge') {
      inner = `<span class="sf-pill is-${tone}">${esc(txt)}</span>`;
    } else {
      inner = `<span class="${rawCell.mono || colType === 'mono' ? 'sf-cell-mono' : ''}">${esc(txt)}</span>`;
    }
    if (rawCell.sub) {
      inner += `<div class="sf-cell-sub">${esc(rawCell.sub)}</div>`;
    }
    return { html: inner, sortVal: String(sortVal) };
  }

  const str = String(rawCell ?? '—');
  // Score pattern like "94/100" inside bar/score/health columns
  const scoreMatch = str.match(/^(\d+(?:\.\d+)?)\s*\/\s*(\d+(?:\.\d+)?)$/);
  if (scoreMatch && (colType === 'bar' || colType === 'progress' || /health|score|điểm|tiến độ|coverage/i.test(colSpec?.label || ''))) {
    const val = Number(scoreMatch[1]);
    const max = Math.max(1, Number(scoreMatch[2]));
    const pct = clamp((val / max) * 100, 0, 100);
    const tone = pct >= 85 ? 'green' : pct >= 65 ? 'yellow' : 'red';
    return {
      html: `
        <div class="sf-cell-bar-wrap">
          <div class="sf-mini-bar"><div class="sf-mini-bar-fill is-${tone}" style="width:${pct.toFixed(1)}%"></div></div>
          <span class="sf-cell-num">${esc(str)}</span>
        </div>
      `,
      sortVal: String(val),
    };
  }

  const autoTone = colType === 'badge' || /status|trạng thái|severity|mức|health|state|kết quả/i.test(colSpec?.label || '')
    ? autoDetectCellTone(str)
    : '';
  if (autoTone || colType === 'badge') {
    return {
      html: `<span class="sf-pill is-${autoTone || 'neutral'}">${esc(str)}</span>`,
      sortVal: str,
    };
  }
  if (colType === 'mono') {
    return { html: `<code class="sf-cell-mono">${esc(str)}</code>`, sortVal: str };
  }
  if (colType === 'number') {
    return { html: `<span class="sf-cell-num">${esc(str)}</span>`, sortVal: String(toNum(str, str)) };
  }
  return { html: esc(str), sortVal: str };
}

function renderTableWidget(spec) {
  const rawCols = Array.isArray(spec.columns) ? spec.columns : [];
  const rawRows = Array.isArray(spec.rows) ? spec.rows : [];
  if (!rawCols.length && !rawRows.length) return '';

  const cols = rawCols.length
    ? rawCols.map((c, idx) => typeof c === 'string'
        ? { key: String(idx), label: c, align: '', type: '' }
        : { key: String(c.key ?? idx), label: String(c.label || c.name || c.key || `Col ${idx + 1}`), align: String(c.align || ''), type: String(c.type || '') })
    : Object.keys(rawRows[0] || {}).filter((k) => !k.startsWith('_')).map((k) => ({ key: k, label: k, align: '', type: '' }));

  const showSearch = spec.searchable !== undefined ? Boolean(spec.searchable) : rawRows.length >= 5;
  const sortable = spec.sortable !== false;

  const theadHtml = cols.map((col, ci) => {
    const alignCls = col.align === 'right' || col.type === 'number' ? 'is-right' : col.align === 'center' ? 'is-center' : '';
    if (!sortable) return `<th class="${alignCls}">${esc(col.label)}</th>`;
    return `
      <th class="${alignCls}">
        <button type="button" class="sf-th-sort" data-sf-table-sort="${ci}" title="Sắp xếp theo ${esc(col.label)}">
          <span>${esc(col.label)}</span>
          <span class="sf-sort-ind" aria-hidden="true">↕</span>
        </button>
      </th>
    `;
  }).join('');

  const tbodyHtml = rawRows.slice(0, 80).map((row) => {
    const isArr = Array.isArray(row);
    const rowTone = !isArr && row && typeof row === 'object' ? normTone(row._tone || row._status || (row.highlight ? 'warn' : ''), '') : '';
    const cells = cols.map((col, ci) => {
      const rawCell = isArr ? row[ci] : (row ? (row[col.key] ?? row[col.label] ?? '') : '');
      const rendered = renderTableCell(rawCell, col);
      const alignCls = col.align === 'right' || col.type === 'number' ? 'is-right' : col.align === 'center' ? 'is-center' : '';
      return `<td class="${alignCls}" data-sort="${esc(rendered.sortVal)}">${rendered.html}</td>`;
    }).join('');
    const searchBlob = cols.map((col, ci) => {
      const rawCell = isArr ? row[ci] : (row ? (row[col.key] ?? row[col.label] ?? '') : '');
      if (rawCell && typeof rawCell === 'object') return `${rawCell.text || ''} ${rawCell.badge || ''} ${rawCell.sub || ''}`;
      return String(rawCell ?? '');
    }).join(' ').toLowerCase();
    return `<tr class="${rowTone ? `is-row-${rowTone}` : ''}" data-row-search="${esc(searchBlob)}">${cells}</tr>`;
  }).join('');

  const searchHtml = showSearch
    ? `<input type="search" class="sf-table-search" data-sf-table-search placeholder="Lọc ${rawRows.length} dòng..." aria-label="Lọc bảng">`
    : '';

  return `
    <div class="sf-widget sf-widget-table" data-sf-table-box>
      ${renderWidgetHeader(spec, searchHtml)}
      <div class="sf-table-scroll">
        <table class="sf-rich-table">
          <thead><tr>${theadHtml}</tr></thead>
          <tbody>${tbodyHtml}</tbody>
        </table>
      </div>
    </div>
  `;
}

function renderCalloutWidget(spec) {
  const tone = normTone(spec.tone || spec.status || spec.level, 'accent');
  const title = String(spec.title || '').trim();
  const text = String(spec.text || spec.body || spec.summary || '').trim();
  const bullets = Array.isArray(spec.bullets) ? spec.bullets
    : Array.isArray(spec.items) ? spec.items
    : [];
  const tags = Array.isArray(spec.tags) ? spec.tags : [];

  return `
    <div class="sf-widget sf-widget-callout is-${tone}">
      <div class="sf-callout-bar" aria-hidden="true"></div>
      <div class="sf-callout-body">
        ${title || spec.badge ? `
          <div class="sf-callout-head">
            ${title ? `<h4 class="sf-callout-title">${esc(title)}</h4>` : ''}
            ${spec.badge ? `<span class="sf-pill is-${tone}">${esc(spec.badge)}</span>` : ''}
          </div>
        ` : ''}
        ${text ? `<p class="sf-callout-text">${esc(text)}</p>` : ''}
        ${bullets.length ? `
          <ul class="sf-callout-list">
            ${bullets.slice(0, 10).map((b) => {
              if (b && typeof b === 'object') {
                const bt = normTone(b.tone || b.status, tone);
                return `<li>${b.badge ? `<span class="sf-pill is-${bt}">${esc(b.badge)}</span> ` : ''}${b.label ? `<strong>${esc(b.label)}:</strong> ` : ''}${esc(b.text || b.desc || '')}</li>`;
              }
              return `<li>${esc(b)}</li>`;
            }).join('')}
          </ul>
        ` : ''}
        ${tags.length ? `<div class="sf-tag-row">${tags.map((t) => `<span class="sf-pill is-neutral">${esc(t)}</span>`).join('')}</div>` : ''}
      </div>
    </div>
  `;
}

function renderTimelineWidget(spec) {
  const items = Array.isArray(spec.items) ? spec.items
    : Array.isArray(spec.steps) ? spec.steps
    : [];
  if (!items.length) return '';

  const visible = items.slice(0, 12);
  const rowsHtml = visible.map((it, idx) => {
    const tone = normTone(it.tone || it.status, idx === 0 ? 'accent' : 'neutral');
    return `
      <div class="sf-tl-item">
        <div class="sf-tl-rail">
          <span class="sf-tl-dot is-${tone}"></span>
          ${idx < visible.length - 1 ? '<span class="sf-tl-line"></span>' : ''}
        </div>
        <div class="sf-tl-content">
          <div class="sf-tl-top">
            <strong class="sf-tl-title">${esc(it.title || it.label || `Bước ${idx + 1}`)}</strong>
            ${it.badge || it.status ? `<span class="sf-pill is-${tone}">${esc(it.badge || it.status)}</span>` : ''}
            ${it.meta || it.date || it.time ? `<span class="sf-tl-meta">${esc(it.meta || it.date || it.time)}</span>` : ''}
          </div>
          ${it.desc || it.detail || it.text ? `<div class="sf-tl-desc">${esc(it.desc || it.detail || it.text)}</div>` : ''}
        </div>
      </div>
    `;
  }).join('');

  return `
    <div class="sf-widget sf-widget-timeline">
      ${renderWidgetHeader(spec)}
      <div class="sf-tl-list">${rowsHtml}</div>
    </div>
  `;
}

function renderComparisonWidget(spec) {
  const items = Array.isArray(spec.items) ? spec.items
    : Array.isArray(spec.options) ? spec.options
    : Array.isArray(spec.cards) ? spec.cards
    : [];
  if (!items.length) return '';

  const cardsHtml = items.slice(0, 4).map((it, idx) => {
    const recommended = Boolean(it.recommended || it.winner);
    const tone = normTone(it.tone || it.status, recommended ? 'green' : cycleTone(idx));
    const pros = Array.isArray(it.pros) ? it.pros : [];
    const cons = Array.isArray(it.cons) ? it.cons : [];
    const bullets = Array.isArray(it.bullets) ? it.bullets : [];
    const metrics = Array.isArray(it.metrics) ? it.metrics : [];

    return `
      <div class="sf-cmp-card ${recommended ? 'is-recommended' : ''} is-${tone}">
        <div class="sf-cmp-head">
          <div>
            <h5 class="sf-cmp-title">${esc(it.title || it.name || `Phương án ${idx + 1}`)}</h5>
            ${it.subtitle ? `<div class="sf-cmp-sub">${esc(it.subtitle)}</div>` : ''}
          </div>
          ${recommended || it.badge ? `<span class="sf-pill is-${recommended ? 'green' : tone}">${esc(it.badge || 'Khuyến nghị')}</span>` : ''}
        </div>
        ${metrics.length ? `
          <div class="sf-cmp-metrics">
            ${metrics.map((m) => `<div class="sf-cmp-m"><span class="sf-cmp-mk">${esc(m.label)}</span><strong class="sf-cmp-mv">${esc(m.value)}</strong></div>`).join('')}
          </div>
        ` : ''}
        ${bullets.length ? `<ul class="sf-cmp-list">${bullets.map((b) => `<li>${esc(b)}</li>`).join('')}</ul>` : ''}
        ${pros.length ? `<ul class="sf-cmp-list is-pros">${pros.map((p) => `<li>+ ${esc(p)}</li>`).join('')}</ul>` : ''}
        ${cons.length ? `<ul class="sf-cmp-list is-cons">${cons.map((c) => `<li>− ${esc(c)}</li>`).join('')}</ul>` : ''}
      </div>
    `;
  }).join('');

  return `
    <div class="sf-widget sf-widget-cmp">
      ${renderWidgetHeader(spec)}
      <div class="sf-cmp-grid">${cardsHtml}</div>
    </div>
  `;
}

function renderSingleWidget(spec, fenceLang = '') {
  const type = inferWidgetType(spec, fenceLang);
  switch (type) {
    case 'kpi': return renderKpiWidget(spec);
    case 'bar': return renderBarWidget(spec);
    case 'donut': return renderDonutWidget(spec);
    case 'line': return renderLineWidget(spec);
    case 'table': return renderTableWidget(spec);
    case 'callout': return renderCalloutWidget(spec);
    case 'timeline': return renderTimelineWidget(spec);
    case 'comparison': return renderComparisonWidget(spec);
    default: return '';
  }
}

/* ==========================================================================
   Slide & Multi-Slide Deck Composition
   ========================================================================== */

function shouldBlockSpanFull(block, layout) {
  if (layout === '1col') return true;
  if (block.span === 'full' || block.span === 2 || block.fullWidth === true) return true;
  if (block.span === 1 || block.half === true) return false;
  const t = inferWidgetType(block);
  return t === 'kpi' || t === 'table' || t === 'callout' || t === 'comparison';
}

function renderSlideBody(slideSpec) {
  const blocks = Array.isArray(slideSpec.blocks) ? slideSpec.blocks
    : Array.isArray(slideSpec.widgets) ? slideSpec.widgets
    : Array.isArray(slideSpec.sections) ? slideSpec.sections
    : [];

  if (!blocks.length) {
    // Allow a slide wrapper around a single inline widget definition
    const singleHtml = renderSingleWidget(slideSpec);
    return singleHtml ? `<div class="sf-slide-grid is-1col"><div class="sf-slide-cell is-full">${singleHtml}</div></div>` : '';
  }

  const layout = String(slideSpec.layout || 'auto').toLowerCase();
  const hasAnyHalf = layout !== '1col' && blocks.some((b) => !shouldBlockSpanFull(b, layout));
  const gridCls = hasAnyHalf ? 'is-2col' : 'is-1col';

  const cellsHtml = blocks.map((blk) => {
    const html = renderSingleWidget(blk);
    if (!html) return '';
    const isFull = shouldBlockSpanFull(blk, layout);
    return `<div class="sf-slide-cell ${isFull ? 'is-full' : ''}">${html}</div>`;
  }).filter(Boolean).join('');

  return `<div class="sf-slide-grid ${gridCls}">${cellsHtml}</div>`;
}

function renderSlideHeader(slideSpec, { kickerDefault = 'VISUAL REPORT', slideNumText = '', actionsHtml = '' } = {}) {
  const kicker = String(slideSpec.kicker || slideSpec.eyebrow || kickerDefault).trim();
  const title = String(slideSpec.title || '').trim();
  const subtitle = String(slideSpec.subtitle || slideSpec.summary || '').trim();
  const badge = String(slideSpec.badge || '').trim();
  const tone = normTone(slideSpec.badgeTone || slideSpec.tone, 'accent');

  return `
    <header class="sf-slide-head">
      <div class="sf-slide-head-left">
        <div class="sf-slide-kicker-row">
          <span class="sf-slide-kicker is-${tone}">${VIZ_ICONS.spark}<span>${esc(kicker)}</span></span>
          ${badge ? `<span class="sf-pill is-${tone}">${esc(badge)}</span>` : ''}
          ${slideNumText ? `<span class="sf-slide-counter">${esc(slideNumText)}</span>` : ''}
        </div>
        ${title ? `<h3 class="sf-slide-title">${esc(title)}</h3>` : ''}
        ${subtitle ? `<p class="sf-slide-sub">${esc(subtitle)}</p>` : ''}
      </div>
      ${actionsHtml ? `<div class="sf-slide-actions">${actionsHtml}</div>` : ''}
    </header>
  `;
}

function renderSlideCard(spec, { vizId, rawJson, isSlideMode = false, inModal = false } = {}) {
  const bodyHtml = renderSlideBody(spec);
  if (!bodyHtml) return '';

  const footer = String(spec.footer || spec.source || '').trim();
  const actionsHtml = inModal
    ? ''
    : `
      <button type="button" class="sf-viz-btn" data-sf-viz-expand="${esc(vizId)}" title="Phóng to chế độ Slide (Fullscreen)">
        ${VIZ_ICONS.expand}<span>Xem Slide</span>
      </button>
      <button type="button" class="sf-viz-btn is-icon" data-sf-viz-json="${esc(vizId)}" title="Xem / ẩn JSON nguồn" aria-label="Toggle spec JSON">
        ${VIZ_ICONS.code}
      </button>
    `;

  const breakoutCls = !inModal && (isSlideMode || (Array.isArray(spec.blocks) && spec.blocks.length >= 2) || inferWidgetType(spec) === 'table' || inferWidgetType(spec) === 'comparison')
    ? 'sf-viz-breakout'
    : 'sf-viz-inline';

  return `
    <section class="sf-viz-card ${breakoutCls} ${isSlideMode ? 'is-slide' : ''}" data-sf-viz-id="${esc(vizId)}">
      ${renderSlideHeader(spec, { kickerDefault: isSlideMode ? 'EXECUTIVE SLIDE' : 'VISUAL INSIGHT', actionsHtml })}
      <div class="sf-slide-body">${bodyHtml}</div>
      ${footer ? `<footer class="sf-slide-foot">${esc(footer)}</footer>` : ''}
      ${inModal ? '' : `
        <div class="sf-viz-json-drawer hidden" data-sf-json-panel="${esc(vizId)}">
          <div class="sf-viz-json-bar">
            <span>Visual Spec JSON</span>
            <button type="button" class="sf-viz-btn" data-sf-viz-copy-json="${esc(vizId)}">${VIZ_ICONS.copy}<span>Copy JSON</span></button>
          </div>
          <pre><code>${esc(rawJson)}</code></pre>
        </div>
      `}
    </section>
  `;
}

function renderDeckCard(spec, { vizId, rawJson, activeIdx = 0, inModal = false } = {}) {
  const slides = Array.isArray(spec.slides) ? spec.slides.filter((s) => s && typeof s === 'object') : [];
  if (!slides.length) return '';
  if (slides.length === 1) {
    const merged = {
      kicker: spec.kicker,
      title: slides[0].title || spec.title,
      subtitle: slides[0].subtitle || spec.subtitle,
      badge: slides[0].badge || spec.badge,
      tone: slides[0].tone || spec.tone,
      footer: slides[0].footer || spec.footer,
      ...slides[0],
    };
    return renderSlideCard(merged, { vizId, rawJson, isSlideMode: true, inModal });
  }

  const safeIdx = clamp(activeIdx, 0, slides.length - 1);
  const deckTitle = String(spec.title || '').trim();

  const tabsHtml = slides.map((sl, i) => `
    <button
      type="button"
      class="sf-deck-tab ${i === safeIdx ? 'is-active' : ''}"
      data-sf-deck-goto="${i}"
      aria-pressed="${i === safeIdx ? 'true' : 'false'}"
    >
      <span class="sf-deck-tab-num">${i + 1}</span>
      <span class="sf-deck-tab-lbl">${esc(sl.tab || sl.title || `Slide ${i + 1}`)}</span>
    </button>
  `).join('');

  const panesHtml = slides.map((sl, i) => `
    <div class="sf-deck-pane ${i === safeIdx ? 'is-active' : ''}" data-sf-deck-pane="${i}">
      ${renderSlideHeader(sl, {
        kickerDefault: sl.kicker || deckTitle || 'SLIDE DECK',
        slideNumText: `Slide ${i + 1} / ${slides.length}`,
      })}
      <div class="sf-slide-body">${renderSlideBody(sl)}</div>
      ${sl.footer ? `<footer class="sf-slide-foot">${esc(sl.footer)}</footer>` : ''}
    </div>
  `).join('');

  return `
    <section class="sf-viz-card sf-viz-deck ${inModal ? '' : 'sf-viz-breakout'} is-slide" data-sf-viz-id="${esc(vizId)}" data-sf-deck-idx="${safeIdx}" data-sf-deck-total="${slides.length}">
      <div class="sf-deck-chrome">
        <div class="sf-deck-tabs" role="tablist" aria-label="Slides">${tabsHtml}</div>
        <div class="sf-deck-controls">
          <button type="button" class="sf-viz-btn is-icon" data-sf-deck-prev title="Slide trước (←)" aria-label="Previous slide" ${safeIdx === 0 ? 'disabled' : ''}>${VIZ_ICONS.chevLeft}</button>
          <span class="sf-deck-pos" data-sf-deck-pos>${safeIdx + 1} / ${slides.length}</span>
          <button type="button" class="sf-viz-btn is-icon" data-sf-deck-next title="Slide tiếp (→)" aria-label="Next slide" ${safeIdx === slides.length - 1 ? 'disabled' : ''}>${VIZ_ICONS.chevRight}</button>
          ${inModal ? '' : `
            <button type="button" class="sf-viz-btn" data-sf-viz-expand="${esc(vizId)}" title="Trình chiếu toàn màn hình">
              ${VIZ_ICONS.expand}<span>Trình chiếu</span>
            </button>
            <button type="button" class="sf-viz-btn is-icon" data-sf-viz-json="${esc(vizId)}" title="Xem / ẩn JSON nguồn" aria-label="Toggle spec JSON">
              ${VIZ_ICONS.code}
            </button>
          `}
        </div>
      </div>
      <div class="sf-deck-viewport">${panesHtml}</div>
      ${inModal ? '' : `
        <div class="sf-viz-json-drawer hidden" data-sf-json-panel="${esc(vizId)}">
          <div class="sf-viz-json-bar">
            <span>Deck Spec JSON</span>
            <button type="button" class="sf-viz-btn" data-sf-viz-copy-json="${esc(vizId)}">${VIZ_ICONS.copy}<span>Copy JSON</span></button>
          </div>
          <pre><code>${esc(rawJson)}</code></pre>
        </div>
      `}
    </section>
  `;
}

/**
 * Main entry point called from renderMarkdown() for visual fenced code blocks.
 * Returns rendered HTML string, or null if the JSON is invalid so caller falls back cleanly.
 */
export function renderVisualFence(lang, rawCode) {
  const cleanLang = String(lang || '').trim().toLowerCase();
  const spec = parseVisualSpec(rawCode);
  if (!spec) return null;

  const type = inferWidgetType(spec, cleanLang);
  if (type === 'unknown') return null;

  const vizId = nextVizId();
  const prettyJson = JSON.stringify(spec, null, 2);
  storeSpec(vizId, { lang: cleanLang, spec, rawJson: prettyJson });

  if (type === 'deck') {
    return renderDeckCard(spec, { vizId, rawJson: prettyJson });
  }

  if (type === 'slide') {
    return renderSlideCard(spec, { vizId, rawJson: prettyJson, isSlideMode: true });
  }

  // Standalone single widget wrapped in a crisp visual card (with Expand to Slide & JSON inspect)
  const wrapped = {
    kicker: cleanLang === 'sf-table' ? 'DATA TABLE' : cleanLang === 'sf-kpi' ? 'KEY METRICS' : 'VISUAL CHART',
    title: spec.title || '',
    subtitle: spec.subtitle || '',
    badge: spec.badge || '',
    tone: spec.tone || 'accent',
    footer: spec.footer || '',
    blocks: [{ ...spec, type, title: '', subtitle: '', badge: '', span: 'full' }],
  };
  const isWide = cleanLang === 'sf-slide' || cleanLang === 'sf-report' || type === 'table' || type === 'comparison' || type === 'kpi';
  return renderSlideCard(wrapped, { vizId, rawJson: prettyJson, isSlideMode: isWide });
}

/**
 * Smooth streaming placeholder while AI is still typing a visual JSON block.
 */
export function renderStreamingVisualPlaceholder(lang, partialRaw = '') {
  const titleMatch = String(partialRaw || '').match(/"title"\s*:\s*"([^"]{2,90})"/);
  const hint = titleMatch ? titleMatch[1] : (String(lang).includes('slide') || String(lang).includes('deck') ? 'Slide báo cáo trực quan' : 'Biểu đồ & bảng dữ liệu');
  return `
    <div class="sf-viz-card sf-viz-breakout sf-viz-skeleton" aria-busy="true" role="status">
      <div class="sf-skel-head">
        <span class="sf-slide-kicker is-accent">${VIZ_ICONS.slides}<span>ĐANG DỰNG VISUAL</span></span>
        <span class="sf-skel-title">${esc(hint)}...</span>
      </div>
      <div class="sf-skel-body">
        <div class="sf-skel-bars">
          <span style="width:78%"></span>
          <span style="width:92%"></span>
          <span style="width:61%"></span>
          <span style="width:84%"></span>
        </div>
        <div class="sf-skel-ring"></div>
      </div>
    </div>
  `;
}

/* ==========================================================================
   Fullscreen Slide Presentation Modal
   ========================================================================== */

let _activeModalEl = null;

function closeSlideModal() {
  if (!_activeModalEl) return;
  const cleanup = _activeModalEl._sfCleanup;
  if (typeof cleanup === 'function') cleanup();
  _activeModalEl.remove();
  _activeModalEl = null;
}

function openSlideModal(vizId, initialDeckIdx = 0) {
  const entry = _SPEC_STORE.get(vizId);
  if (!entry) return;
  closeSlideModal();

  const { spec, lang, rawJson } = entry;
  const type = inferWidgetType(spec, lang);
  let innerHtml = '';
  if (type === 'deck') {
    innerHtml = renderDeckCard(spec, { vizId, rawJson, activeIdx: initialDeckIdx, inModal: true });
  } else if (type === 'slide') {
    innerHtml = renderSlideCard(spec, { vizId, rawJson, isSlideMode: true, inModal: true });
  } else {
    const wrapped = {
      kicker: 'PRESENTATION VIEW',
      title: spec.title || '',
      subtitle: spec.subtitle || '',
      badge: spec.badge || '',
      tone: spec.tone || 'accent',
      footer: spec.footer || '',
      blocks: [{ ...spec, type, title: '', subtitle: '', badge: '', span: 'full' }],
    };
    innerHtml = renderSlideCard(wrapped, { vizId, rawJson, isSlideMode: true, inModal: true });
  }

  const overlay = document.createElement('div');
  overlay.className = 'sf-slide-modal-overlay';
  overlay.setAttribute('role', 'dialog');
  overlay.setAttribute('aria-modal', 'true');
  overlay.setAttribute('aria-label', spec.title || 'Slide Presentation');
  overlay.innerHTML = `
    <div class="sf-slide-modal-shell">
      <div class="sf-slide-modal-topbar">
        <div class="sf-slide-modal-ident">
          ${VIZ_ICONS.slides}
          <span>Slide Presentation</span>
          <span class="sf-slide-modal-hint">Esc để đóng · ← / → để chuyển slide</span>
        </div>
        <div class="sf-slide-modal-tools">
          <button type="button" class="sf-viz-btn" data-sf-viz-copy-json="${esc(vizId)}">${VIZ_ICONS.copy}<span>Copy JSON</span></button>
          <button type="button" class="sf-viz-btn is-icon sf-modal-close" aria-label="Đóng trình chiếu">${VIZ_ICONS.close}</button>
        </div>
      </div>
      <div class="sf-slide-modal-stage">${innerHtml}</div>
    </div>
  `;

  document.body.appendChild(overlay);
  _activeModalEl = overlay;

  bindChatVisualEvents(overlay);

  const onKeyDown = (e) => {
    if (e.key === 'Escape') {
      e.preventDefault();
      closeSlideModal();
      return;
    }
    const deck = overlay.querySelector('.sf-viz-deck');
    if (!deck) return;
    if (e.key === 'ArrowRight' || e.key === 'PageDown') {
      e.preventDefault();
      stepDeck(deck, 1);
    } else if (e.key === 'ArrowLeft' || e.key === 'PageUp') {
      e.preventDefault();
      stepDeck(deck, -1);
    }
  };
  window.addEventListener('keydown', onKeyDown);
  overlay._sfCleanup = () => window.removeEventListener('keydown', onKeyDown);

  overlay.addEventListener('click', (e) => {
    if (e.target === overlay || e.target.closest('.sf-modal-close')) {
      closeSlideModal();
    }
  });
  overlay.querySelector('.sf-modal-close')?.focus();
}

/* ==========================================================================
   Interactive Event Delegation (Decks, Tables, Hover Readouts, Modal)
   ========================================================================== */

function setDeckSlide(deckEl, nextIdx) {
  if (!deckEl) return;
  const total = Number(deckEl.dataset.sfDeckTotal || 0);
  if (total <= 1) return;
  const idx = clamp(nextIdx, 0, total - 1);
  deckEl.dataset.sfDeckIdx = String(idx);

  deckEl.querySelectorAll(':scope > .sf-deck-viewport > [data-sf-deck-pane]').forEach((pane) => {
    pane.classList.toggle('is-active', Number(pane.dataset.sfDeckPane) === idx);
  });
  deckEl.querySelectorAll(':scope > .sf-deck-chrome [data-sf-deck-goto]').forEach((tab) => {
    const active = Number(tab.dataset.sfDeckGoto) === idx;
    tab.classList.toggle('is-active', active);
    tab.setAttribute('aria-pressed', active ? 'true' : 'false');
  });
  const posEl = deckEl.querySelector(':scope > .sf-deck-chrome [data-sf-deck-pos]');
  if (posEl) posEl.textContent = `${idx + 1} / ${total}`;
  const prevBtn = deckEl.querySelector(':scope > .sf-deck-chrome [data-sf-deck-prev]');
  const nextBtn = deckEl.querySelector(':scope > .sf-deck-chrome [data-sf-deck-next]');
  if (prevBtn) prevBtn.disabled = idx <= 0;
  if (nextBtn) nextBtn.disabled = idx >= total - 1;
}

function stepDeck(deckEl, delta) {
  const cur = Number(deckEl?.dataset?.sfDeckIdx || 0);
  setDeckSlide(deckEl, cur + delta);
}

export function bindChatVisualEvents(rootEl) {
  if (!rootEl || rootEl._sfVizBound) return;
  rootEl._sfVizBound = true;

  rootEl.addEventListener('click', async (e) => {
    const target = e.target;
    if (!(target instanceof Element)) return;

    // 1) Deck slide navigation
    const prevBtn = target.closest('[data-sf-deck-prev]');
    if (prevBtn) {
      stepDeck(prevBtn.closest('.sf-viz-deck'), -1);
      return;
    }
    const nextBtn = target.closest('[data-sf-deck-next]');
    if (nextBtn) {
      stepDeck(nextBtn.closest('.sf-viz-deck'), 1);
      return;
    }
    const gotoBtn = target.closest('[data-sf-deck-goto]');
    if (gotoBtn) {
      setDeckSlide(gotoBtn.closest('.sf-viz-deck'), Number(gotoBtn.dataset.sfDeckGoto || 0));
      return;
    }

    // 2) Fullscreen slide modal
    const expandBtn = target.closest('[data-sf-viz-expand]');
    if (expandBtn) {
      const vizId = expandBtn.dataset.sfVizExpand;
      const deckEl = expandBtn.closest('.sf-viz-deck');
      const activeIdx = deckEl ? Number(deckEl.dataset.sfDeckIdx || 0) : 0;
      openSlideModal(vizId, activeIdx);
      return;
    }

    // 3) Toggle raw JSON drawer
    const jsonBtn = target.closest('[data-sf-viz-json]');
    if (jsonBtn) {
      const vizId = jsonBtn.dataset.sfVizJson;
      const panel = rootEl.querySelector(`[data-sf-json-panel="${CSS.escape(vizId)}"]`);
      if (panel) panel.classList.toggle('hidden');
      return;
    }

    // 4) Copy JSON
    const copyBtn = target.closest('[data-sf-viz-copy-json]');
    if (copyBtn) {
      const entry = _SPEC_STORE.get(copyBtn.dataset.sfVizCopyJson);
      if (!entry) return;
      try {
        await navigator.clipboard.writeText(entry.rawJson);
        if (typeof window.toast === 'function') window.toast('📋 Đã copy Visual Spec JSON');
      } catch (_) {}
      return;
    }

    // 5) Table column sorting
    const sortBtn = target.closest('[data-sf-table-sort]');
    if (sortBtn) {
      const box = sortBtn.closest('[data-sf-table-box]');
      const tbody = box?.querySelector('tbody');
      if (!tbody) return;
      const colIdx = Number(sortBtn.dataset.sfTableSort);
      const nextDir = sortBtn.dataset.sortDir === 'asc' ? 'desc' : 'asc';
      box.querySelectorAll('[data-sf-table-sort]').forEach((b) => {
        b.dataset.sortDir = '';
        const ind = b.querySelector('.sf-sort-ind');
        if (ind) ind.textContent = '↕';
      });
      sortBtn.dataset.sortDir = nextDir;
      const ind = sortBtn.querySelector('.sf-sort-ind');
      if (ind) ind.textContent = nextDir === 'asc' ? '↑' : '↓';

      const rows = Array.from(tbody.querySelectorAll('tr'));
      rows.sort((ra, rb) => {
        const va = ra.children[colIdx]?.dataset?.sort ?? ra.children[colIdx]?.textContent ?? '';
        const vb = rb.children[colIdx]?.dataset?.sort ?? rb.children[colIdx]?.textContent ?? '';
        const na = Number(va);
        const nb = Number(vb);
        const cmp = (!Number.isNaN(na) && !Number.isNaN(nb) && va !== '' && vb !== '')
          ? (na - nb)
          : String(va).localeCompare(String(vb), 'vi', { numeric: true, sensitivity: 'base' });
        return nextDir === 'asc' ? cmp : -cmp;
      });
      rows.forEach((r) => tbody.appendChild(r));
    }
  });

  // 6) Table quick search
  rootEl.addEventListener('input', (e) => {
    const input = e.target;
    if (!(input instanceof HTMLInputElement) || !input.matches('[data-sf-table-search]')) return;
    const q = input.value.trim().toLowerCase();
    const box = input.closest('[data-sf-table-box]');
    box?.querySelectorAll('tbody tr').forEach((tr) => {
      const blob = tr.dataset.rowSearch || '';
      tr.style.display = !q || blob.includes(q) ? '' : 'none';
    });
  });

  // 7) Donut & SVG chart hover readouts
  rootEl.addEventListener('mouseover', (e) => {
    const target = e.target;
    if (!(target instanceof Element)) return;

    const donutHit = target.closest('[data-sf-donut-idx]');
    if (donutHit) {
      const box = donutHit.closest('[data-sf-donut-box]');
      if (!box) return;
      const idx = donutHit.dataset.sfDonutIdx;
      box.querySelectorAll('[data-sf-donut-idx]').forEach((el) => {
        el.classList.toggle('is-dim', el.dataset.sfDonutIdx !== idx);
        el.classList.toggle('is-hot', el.dataset.sfDonutIdx === idx);
      });
      const cval = box.querySelector('[data-sf-donut-cval]');
      const clbl = box.querySelector('[data-sf-donut-clbl]');
      if (cval && donutHit.dataset.sfDonutVal) cval.textContent = donutHit.dataset.sfDonutVal;
      if (clbl && donutHit.dataset.sfDonutLbl) clbl.textContent = donutHit.dataset.sfDonutLbl;
      return;
    }

    const ptHit = target.closest('[data-sf-chart-pt]');
    if (ptHit) {
      const box = ptHit.closest('[data-sf-chart-box]');
      const ro = box?.querySelector('[data-sf-chart-readout]');
      if (ro) ro.textContent = ptHit.dataset.sfChartPt || '';
    }
  });

  rootEl.addEventListener('mouseout', (e) => {
    const target = e.target;
    if (!(target instanceof Element)) return;
    const donutHit = target.closest('[data-sf-donut-idx]');
    if (donutHit) {
      const box = donutHit.closest('[data-sf-donut-box]');
      if (!box) return;
      const rel = e.relatedTarget instanceof Element ? e.relatedTarget.closest('[data-sf-donut-idx]') : null;
      if (rel && rel.closest('[data-sf-donut-box]') === box) return;
      box.querySelectorAll('[data-sf-donut-idx]').forEach((el) => {
        el.classList.remove('is-dim', 'is-hot');
      });
      const cval = box.querySelector('[data-sf-donut-cval]');
      const clbl = box.querySelector('[data-sf-donut-clbl]');
      if (cval) cval.textContent = box.dataset.defaultVal || '';
      if (clbl) clbl.textContent = box.dataset.defaultLbl || '';
    }
  });
}

/**
 * Helper to detect if rendered markdown HTML contains a wide visual breakout card.
 */
export function hasWideVisualHtml(html) {
  return typeof html === 'string' && html.includes('sf-viz-breakout');
}
