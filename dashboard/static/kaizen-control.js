// Phase 10: Zero-Human Autonomous Kaizen Factory UI (ES Module, Zero-Build)
// Streamlined, zero-duplication operations deck:
//   - Compact Header & 4-Cell Hairline Telemetry Strip
//   - 1-Line Git Sync Action Bar (auto-expands only on pending merges / conflicts)
//   - Single Live Active Workers Strip (with direct Detail & Stop actions)
//   - Unified Full-Width Tabbed Workspace: Chu kỳ | Hàng đợi | Hệ thống

import { apiJson as kzApi } from './api-json.js?v=1';

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function kzPill(label, tone = '', title = '') {
  const titleAttr = title ? ` title="${esc(title)}"` : '';
  return `<span class="kz-pill ${tone}"${titleAttr}>${esc(label)}</span>`;
}

function pill(label, colorVar = 'var(--muted)') {
  if (colorVar === 'var(--green)') return kzPill(label, 'is-ok');
  if (colorVar === 'var(--yellow)') return kzPill(label, 'is-warn');
  if (colorVar === 'var(--red)') return kzPill(label, 'is-err');
  if (colorVar === 'var(--accent)') return kzPill(label, 'is-accent');
  if (colorVar === 'var(--cyan)') return kzPill(label, 'is-cyan');
  return kzPill(label, '');
}

function fmtTokens(n) {
  if (n == null) return '—';
  const v = Number(n);
  if (Number.isNaN(v)) return '—';
  if (v >= 1e6) return (v / 1e6).toFixed(2) + 'M';
  if (v >= 1e3) return (v / 1e3).toFixed(1) + 'K';
  return String(v);
}

function fmtElapsed(ms) {
  if (ms == null || Number.isNaN(Number(ms))) return '—';
  const totalSec = Math.max(0, Math.floor(Number(ms) / 1000));
  if (totalSec < 60) return `${totalSec}s`;
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  if (mins < 60) return `${mins}m ${String(secs).padStart(2, '0')}s`;
  const hrs = Math.floor(mins / 60);
  return `${hrs}h ${String(mins % 60).padStart(2, '0')}m`;
}

function parseIsoDate(iso) {
  if (!iso) return null;
  const raw = String(iso).trim();
  if (!raw) return null;
  const d = new Date(raw);
  return Number.isNaN(d.getTime()) ? null : d;
}

function pad2(n) {
  return String(n).padStart(2, '0');
}

function fmtFullDateTime(iso) {
  const d = parseIsoDate(iso);
  if (!d) return '';
  return `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())} ${pad2(d.getDate())}/${pad2(d.getMonth() + 1)}/${d.getFullYear()}`;
}

export function fmtCycleStart(iso, now = new Date()) {
  const d = parseIsoDate(iso);
  if (!d) return '';
  const hhmm = `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  const sameDay =
    d.getFullYear() === now.getFullYear()
    && d.getMonth() === now.getMonth()
    && d.getDate() === now.getDate();
  if (sameDay) return `${hhmm}:${pad2(d.getSeconds())}`;
  const ddmm = `${pad2(d.getDate())}/${pad2(d.getMonth() + 1)}`;
  return d.getFullYear() === now.getFullYear() ? `${ddmm} ${hhmm}` : `${ddmm}/${d.getFullYear()} ${hhmm}`;
}

function fmtDuration(ms) {
  if (ms == null || Number.isNaN(Number(ms))) return '';
  const n = Math.max(0, Number(ms));
  if (n > 0 && n < 1000) return '<1s';
  return fmtElapsed(n);
}

function resolveCycleDurationMs(cycle, live = null) {
  if (live && live.elapsed_ms != null && Number.isFinite(Number(live.elapsed_ms))) {
    return Math.max(0, Number(live.elapsed_ms));
  }
  const raw = cycle?.duration_ms;
  if (raw != null && raw !== '' && Number.isFinite(Number(raw)) && Number(raw) > 0) {
    return Number(raw);
  }
  if (String(cycle?.failure_reason || '') !== 'interrupted_restart') {
    const startDate = parseIsoDate(cycle?.started_at || cycle?.created_at);
    const endDate = parseIsoDate(cycle?.finished_at);
    if (startDate && endDate && endDate.getTime() > startDate.getTime()) {
      return endDate.getTime() - startDate.getTime();
    }
  }
  return null;
}

export function fmtCycleTimingTitle({ startedAt = '', finishedAt = '', durationMs = null } = {}) {
  const parts = [];
  const startFull = fmtFullDateTime(startedAt);
  if (startFull) parts.push(`Bắt đầu: ${startFull}`);
  const durText = durationMs != null ? fmtDuration(durationMs) : '';
  if (durText) parts.push(`Thời lượng: ${durText}`);
  const endFull = fmtFullDateTime(finishedAt);
  if (endFull) parts.push(`Kết thúc: ${endFull}`);
  return parts.join(' · ');
}

export function axisBadge(axis) {
  const map = {
    space: { label: 'Space', tone: 'is-cyan' },
    time: { label: 'Time', tone: 'is-warn' },
    energy: { label: 'Energy', tone: 'is-ok' },
  };
  const m = map[String(axis || '').toLowerCase()] || { label: axis || '3D', tone: '' };
  return kzPill(m.label, m.tone);
}

// Extracts leading [bracket] prefixes (model critique, Meta-Kaizen, Self-Audit)
// into subtle micro-tags so human-readable task copy leads every row.
export function parseTaskTitle(raw) {
  let text = String(raw || '').trim();
  const tags = [];
  const seen = new Set();
  while (text.startsWith('[')) {
    const closeIdx = text.indexOf(']');
    if (closeIdx <= 1 || closeIdx > 72) break;
    const rawTag = text.slice(1, closeIdx).trim();
    const rest = text.slice(closeIdx + 1).replace(/^\s*[:\-–—]\s*/, '').trim();
    if (!rest) break;
    let label = rawTag;
    let tone = '';
    if (/^meta-kaizen$/i.test(rawTag)) {
      label = 'Meta-Kaizen';
      tone = 'is-cyan';
    } else if (/^self-audit/i.test(rawTag)) {
      label = rawTag;
      tone = 'is-warn';
    } else if (rawTag.includes('/') || /critique|critic/i.test(rawTag)) {
      const cleaned = rawTag.replace(/\s+(critique|critic)$/i, '').trim();
      const parts = cleaned.split('/');
      label = parts[parts.length - 1] || cleaned;
      tone = 'is-subtle';
    } else {
      tone = 'is-subtle';
    }
    const key = label.toLowerCase();
    if (!seen.has(key)) {
      seen.add(key);
      tags.push({ label, title: rawTag, tone });
    }
    text = rest;
  }
  return { title: text || String(raw || '').trim(), tags };
}

export function renderTaskTags(tags) {
  if (!Array.isArray(tags) || !tags.length) return '';
  return tags.map((t) => `<span class="kz-tag ${t.tone || ''}" title="${esc(t.title)}">${esc(t.label)}</span>`).join('');
}

function resolveOutcomeClass(cycleOrStatus, explicitOutcome = '') {
  const rawOc = String(
    explicitOutcome || (typeof cycleOrStatus === 'object' && cycleOrStatus ? cycleOrStatus.outcome_class : '') || ''
  ).trim().toUpperCase();
  if (rawOc) return rawOc;
  const st = String(
    typeof cycleOrStatus === 'object' && cycleOrStatus ? cycleOrStatus.status : cycleOrStatus || ''
  ).toLowerCase();
  if (st === 'merged') return 'MERGED';
  if (st === 'exported') return 'VERIFIED';
  if (st === 'rolled_back') return 'ROLLED_BACK';
  if (st === 'discarded') return 'REJECTED';
  if (st === 'running') return 'RUNNING';
  if (st === 'deferred') return 'DEFERRED';
  if (st === 'failed') return 'INFRA_ERROR';
  return 'UNKNOWN';
}

function cycleBadge(status, outcomeClass = '') {
  const oc = resolveOutcomeClass(status, outcomeClass);
  const map = {
    MERGED: { label: '✓ Merged', tone: 'is-ok' },
    VERIFIED: { label: '✓ Verified', tone: 'is-cyan' },
    REJECTED: { label: '✕ Rejected', tone: 'is-err' },
    NEEDS_REVISION: { label: '↻ Revise', tone: 'is-warn' },
    BASELINE_FAILED: { label: '⚠ Baseline', tone: 'is-warn' },
    INFRA_ERROR: { label: '⚡ Infra', tone: 'is-warn' },
    GATEWAY_UNAVAILABLE: { label: '🔌 Gateway', tone: 'is-warn' },
    CANCELLED: { label: '■ Cancelled', tone: '' },
    ROLLED_BACK: { label: '↩ Rollback', tone: 'is-err' },
    DRY_RUN_PASSED: { label: '✓ Dry-Run', tone: 'is-cyan' },
    DEFERRED: { label: '⏸ Deferred', tone: 'is-warn' },
    RUNNING: { label: '● Running', tone: 'is-accent' },
  };
  const m = map[oc] || { label: String(status || oc || 'unknown'), tone: '' };
  return kzPill(m.label, m.tone);
}

const kzState = {
  rootEl: null,
  projects: [],
  selectedSlug: 'factory',
  statusData: null,
  projectData: null,
  scoutData: null,
  proposalsData: [],
  activeTab: 'cycles',
  cycleFilter: 'all',
  proposalProjectFilter: 'all',
  proposalStateFilter: 'pending_approval',
  busy: false,
  onMutated: null,
  pollTimer: null,
  refresh: null,
  detail: null,
};

function openCycleDetailModal(cycle, live) {
  const existing = document.getElementById('kz-cycle-detail-modal');
  if (existing) existing.remove();

  const cv = cycle.council_verdict || {};
  const pv = cycle.pareto_verdict || {};
  const pre = cv.pre_critique || {};
  const transcript = Array.isArray(cv.debate_transcript) ? cv.debate_transcript : [];
  const votes = Array.isArray(cv.votes) ? cv.votes : [];
  const gains = pv.axis_gains_pct || {};
  const cTok = live
    ? Math.max(Number(cycle.tokens_used || 0), Number(live.tokens_used || 0), Number(live.estimated_stream_tokens || 0))
    : Number(cycle.tokens_used || 0);
  const modalNow = new Date();
  const modalStartIso = cycle.started_at || live?.started_at || cycle.created_at || '';
  const modalStartLabel = fmtCycleStart(modalStartIso, modalNow);
  const modalDurMs = resolveCycleDurationMs(cycle, live);
  const modalDurLabel = modalDurMs != null ? fmtDuration(modalDurMs) : '';
  const modalTimingTitle = fmtCycleTimingTitle({
    startedAt: modalStartIso,
    finishedAt: cycle.finished_at,
    durationMs: modalDurMs,
  });

  const renderList = (title, arr, color = 'var(--text)') => {
    if (!Array.isArray(arr) || !arr.length) return '';
    return `
      <div style="margin-top:6px">
        <div style="font-size:11px;font-weight:700;color:var(--muted);margin-bottom:3px">${esc(title)}</div>
        <ul style="margin:0;padding-left:18px;font-size:11.5px;color:${color};line-height:1.45">
          ${arr.map((item) => `<li>${esc(typeof item === 'string' ? item : JSON.stringify(item))}</li>`).join('')}
        </ul>
      </div>
    `;
  };

  const awaitingMerge = cycle.status === 'exported' && cycle.exported_branch && cycle.approval_status !== 'approved_merged' && cycle.approval_status !== 'rejected';
  const modal = document.createElement('div');
  modal.id = 'kz-cycle-detail-modal';
  modal.setAttribute('role', 'dialog');
  modal.setAttribute('aria-modal', 'true');
  modal.setAttribute('aria-label', `Chi tiết chu kỳ ${cycle.id || ''}`);
  modal.style.cssText = 'position:fixed;inset:0;z-index:9999;background:var(--overlay, rgba(0,0,0,0.68));display:flex;align-items:center;justify-content:center;padding:18px';
  modal.innerHTML = `
    <div style="background:var(--bg2, #111827);border:1px solid var(--border);border-radius:10px;max-width:860px;width:100%;max-height:86vh;display:flex;flex-direction:column;overflow:hidden;box-shadow:var(--shadow, 0 20px 50px rgba(0,0,0,0.45))">
      <div style="padding:12px 16px;border-bottom:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          ${cycleBadge(cycle.status, cycle.outcome_class)}
          ${axisBadge(cycle.axis)}
          <span class="mono" style="font-size:12px;font-weight:700">${esc(cycle.id)}</span>
          <span class="mono" style="font-size:11px;color:var(--green)">${fmtTokens(cTok)} tok${Number(cycle.cached_input_tokens || 0) > 0 ? ` (bill ${fmtTokens(cycle.billable_tokens || cTok)} · cache ${fmtTokens(cycle.cached_input_tokens)})` : ''}</span>
          ${modalStartLabel ? `<span class="mono" style="font-size:11px;color:var(--muted)"${modalTimingTitle ? ` title="${esc(modalTimingTitle)}"` : ''}>Bắt đầu <time datetime="${esc(modalStartIso)}">${esc(modalStartLabel)}</time></span>` : ''}
          ${modalDurLabel ? `<span class="mono" style="font-size:11px;color:var(--muted)"${modalTimingTitle ? ` title="${esc(modalTimingTitle)}"` : ''}>${esc(modalDurLabel)}</span>` : ''}
          ${cv.rounds_completed ? pill(`💬 ${cv.rounds_completed} vòng phản biện`, 'var(--cyan)') : ''}
          ${cycle.checkpoint_path ? pill('💾 Checkpoint saved', 'var(--yellow)') : ''}
          ${cycle.resumed_from_cycle_id ? pill(`↩ Resumed ${String(cycle.resumed_from_cycle_id).slice(-7)}`, 'var(--cyan)') : ''}
        </div>
        <div style="display:flex;align-items:center;gap:6px">
          ${awaitingMerge ? `<button type="button" class="btn btn-xs" id="kz-modal-reject-branch-btn" style="color:var(--red);border-color:rgba(241,91,88,.45)">Bỏ nhánh này</button>` : ''}
          <button type="button" class="btn btn-xs" id="kz-modal-close-btn">✕ Đóng</button>
        </div>
      </div>
      <div style="padding:14px 16px;overflow-y:auto;display:flex;flex-direction:column;gap:12px;font-size:12px">
        <div style="padding:10px 12px;border:1px solid var(--border);border-radius:8px;background:var(--bg)">
          <div style="font-size:11px;font-weight:700;color:var(--muted);margin-bottom:4px">TÓM TẮT KẾT QUẢ${cycle.failure_reason ? ` · ${esc(cycle.failure_reason)}` : ''}</div>
          <div style="white-space:pre-wrap;line-height:1.5;color:var(--text)">${esc(cycle.summary || cycle.rollback_reason || live?.stage || 'Đang chạy...')}</div>
          ${Array.isArray(cv.pinned_required_fixes) && cv.pinned_required_fixes.length ? renderList('Danh sách lỗi cố định (Scope-Locked)', cv.pinned_required_fixes.map((p) => `[${p.id || 'F?'}] (${p.status || 'open'}) ${p.text || ''}`), 'var(--yellow)') : ''}
          ${Array.isArray(cv.deferred_improvements) && cv.deferred_improvements.length ? renderList('Cải tiến phụ chuyển sang đợt sau', cv.deferred_improvements, 'var(--muted)') : ''}
          ${cycle.exported_branch ? `
            <div class="mono" style="margin-top:6px;font-size:11px;color:var(--cyan)">
              ⎇ Branch: <strong>${esc(cycle.exported_branch)}</strong>${cycle.pushed_remote ? ' · ↑ ' + esc(cycle.pushed_remote) : ''}
              ${cycle.pr_url ? ` · <a href="${esc(cycle.pr_url)}" target="_blank" rel="noopener noreferrer" style="color:var(--cyan);text-decoration:underline">Mở GitHub PR</a>` : ''}
            </div>
          ` : ''}
        </div>

        ${Object.keys(gains).length ? `
          <div style="padding:10px 12px;border:1px solid var(--border);border-radius:8px;background:var(--bg)">
            <div style="font-size:11px;font-weight:700;color:var(--muted);margin-bottom:4px">3D PARETO GAINS (${esc(pv.verdict || '—')})</div>
            <div class="mono" style="display:flex;gap:14px;flex-wrap:wrap;font-size:11.5px">
              <span>Space: <strong>${Number(gains.space || 0).toFixed(2)}%</strong></span>
              <span>Time: <strong>${Number(gains.time || 0).toFixed(2)}%</strong></span>
              <span>Energy: <strong>${Number(gains.energy || 0).toFixed(2)}%</strong></span>
            </div>
            ${renderList('Lý do Pareto / Verify', pv.reasons)}
          </div>
        ` : ''}

        ${pre && (pre.analysis || (pre.counterarguments && pre.counterarguments.length) || (pre.guardrails && pre.guardrails.length)) ? `
          <div style="padding:10px 12px;border:1px solid var(--cyan);border-radius:8px;background:var(--bg)">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:4px;flex-wrap:wrap">
              <strong style="color:var(--cyan);font-size:11.5px">🧠 PHẢN BIỆN TRƯỚC THI CÔNG (${esc(pre.model || 'gpt-6.3-astra')})${pre.failover_from ? ` · <span style="color:var(--yellow);font-weight:600">↪ fallback từ ${esc(pre.failover_from)}</span>` : ''}</strong>
              ${pill(`Decision: ${pre.decision || '—'} · Risk: ${pre.risk_level || '—'}`, pre.decision === 'reject' ? 'var(--red)' : 'var(--cyan)')}
            </div>
            ${pre.analysis ? `<div style="white-space:pre-wrap;line-height:1.5;margin-top:4px">${esc(pre.analysis)}</div>` : ''}
            ${renderList('Phản biện / Rủi ro (Counterarguments)', pre.counterarguments, 'var(--yellow)')}
            ${renderList('Rào chắn bắt buộc (Guardrails)', pre.guardrails, 'var(--green)')}
            ${renderList('Kế hoạch đề xuất (Recommended Plan)', pre.recommended_plan)}
            ${renderList('Phạm vi file thu hẹp (Narrowed Paths)', pre.narrowed_target_paths)}
          </div>
        ` : ''}

        ${transcript.length ? `
          <div style="padding:10px 12px;border:1px solid var(--border);border-radius:8px;background:var(--bg)">
            <div style="font-size:11.5px;font-weight:700;color:var(--accent);margin-bottom:8px">💬 DIỄN BIẾN PHẢN BIỆN &amp; CHỈNH SỬA QUA LẠI (${transcript.length} lượt)</div>
            <div style="display:flex;flex-direction:column;gap:8px">
              ${transcript.map((turn) => {
                const ph = String(turn.phase || '');
                const badgeClr = ph === 'pre_critique' ? 'var(--cyan)' : (ph === 'builder' ? 'var(--accent)' : (ph === 'verification_failed' ? 'var(--red)' : 'var(--green)'));
                return `
                  <div style="padding:8px 10px;border:1px solid var(--border);border-left:3px solid ${badgeClr};border-radius:6px">
                    <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:4px">
                      <span class="mono" style="font-size:11px;font-weight:700;color:${badgeClr}">Vòng #${esc(turn.round ?? 0)} · ${esc(turn.speaker || ph)}</span>
                      <span class="mono" style="font-size:10.5px;color:var(--muted)">
                        ${turn.tokens_used ? fmtTokens(turn.tokens_used) + ' tok' : ''}
                        ${turn.approval_pct != null ? ` · Quorum ${Number(turn.approval_pct).toFixed(1)}% (${turn.passed ? 'PASS' : 'REVISE/REJECT'})` : ''}
                        ${turn.decision ? ` · ${turn.decision}` : ''}
                      </span>
                    </div>
                    ${turn.analysis ? `<div style="white-space:pre-wrap;line-height:1.45;font-size:11.5px">${esc(turn.analysis)}</div>` : ''}
                    ${turn.summary ? `<div style="white-space:pre-wrap;line-height:1.45;font-size:11.5px;color:var(--muted)">${esc(turn.summary)}</div>` : ''}
                    ${renderList('Lỗi kiểm chứng', turn.reasons, 'var(--red)')}
                    ${turn.test_tail ? `<pre class="mono" style="margin:6px 0 0;padding:6px;background:var(--code-bg, rgba(0,0,0,0.35));color:var(--code-text, var(--text));border-radius:4px;font-size:10.5px;overflow:auto;max-height:140px;white-space:pre-wrap">${esc(turn.test_tail)}</pre>` : ''}
                    ${Array.isArray(turn.votes) ? turn.votes.map((vt) => `
                      <div style="margin-top:5px;padding-top:5px;border-top:1px dashed var(--border);font-size:11.5px">
                        <span class="mono" style="font-weight:700;color:${vt.vote === 'approve' ? 'var(--green)' : (vt.vote === 'revise' ? 'var(--yellow)' : 'var(--red)')}">[${esc(String(vt.vote || '').toUpperCase())} · w=${esc(vt.weight ?? 1)}] ${esc(vt.model_name || vt.role_key)}</span>${vt.failover_from ? ` <span class="mono" style="font-size:10px;color:var(--yellow)">(↪ fallback từ ${esc(vt.failover_from)})</span>` : ''}:
                        <div style="white-space:pre-wrap;line-height:1.45;margin-top:2px">${esc(vt.rationale || '—')}</div>
                        ${renderList('Yêu cầu sửa bắt buộc', vt.required_fixes, 'var(--yellow)')}
                      </div>
                    `).join('') : ''}
                  </div>
                `;
              }).join('')}
            </div>
          </div>
        ` : (votes.length ? `
          <div style="padding:10px 12px;border:1px solid var(--border);border-radius:8px;background:var(--bg)">
            <div style="font-size:11.5px;font-weight:700;color:var(--muted);margin-bottom:6px">⚖️ PHIẾU HỘI ĐỒNG ĐỒNG THUẬN (${Number(cv.approval_pct ?? cv.score_pct ?? 0).toFixed(1)}%)</div>
            ${votes.map((vt) => `
              <div style="padding:6px 8px;border:1px solid var(--border);border-radius:6px;margin-bottom:6px">
                <div class="mono" style="font-size:11px;font-weight:700;color:${vt.vote === 'approve' ? 'var(--green)' : (vt.vote === 'revise' ? 'var(--yellow)' : 'var(--red)')}">
                  [${esc(String(vt.vote || '').toUpperCase())} · w=${esc(vt.weight ?? 1)}] ${esc(vt.display_name || vt.role_key)} (${esc(vt.model_name || vt.model_gateway || 'local')})
                </div>
                <div style="white-space:pre-wrap;line-height:1.45;margin-top:3px;font-size:11.5px">${esc(vt.rationale || '—')}</div>
                ${renderList('Yêu cầu sửa bắt buộc', vt.required_fixes, 'var(--yellow)')}
              </div>
            `).join('')}
          </div>
        ` : '')}
      </div>
    </div>
  `;

  const onKeyDown = (ev) => {
    if (ev.key === 'Escape') close();
  };
  const close = () => {
    document.removeEventListener('keydown', onKeyDown);
    modal.remove();
  };
  document.addEventListener('keydown', onKeyDown);
  modal.addEventListener('click', (ev) => {
    if (ev.target === modal) close();
  });
  const closeBtn = modal.querySelector('#kz-modal-close-btn');
  closeBtn?.addEventListener('click', close);
  modal.querySelector('#kz-modal-reject-branch-btn')?.addEventListener('click', async () => {
    const cid = String(cycle.id || '');
    if (!cid) return;
    close();
    kzState.busy = true;
    renderKaizenPanel();
    try {
      const { data } = await kzApi(`/api/kaizen/cycles/${encodeURIComponent(cid)}/reject`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ rejected_by: 'dashboard_ui', reason: 'Removed from batch sync via detail modal' }),
      });
      if (typeof window.toast === 'function') {
        window.toast(data?.ok ? '✕ Đã loại bỏ nhánh tối ưu khỏi lượt gộp' : `❌ ${data?.error}`);
      }
    } finally {
      kzState.busy = false;
      await refreshKaizen();
    }
  });
  document.body.appendChild(modal);
  closeBtn?.focus();
}

function fmtRamGb(mb) {
  if (mb == null || Number.isNaN(Number(mb))) return '—';
  return (Number(mb) / 1024).toFixed(1) + ' GB';
}

function fmtShortTime(iso) {
  if (!iso) return 'chưa tick';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso).slice(11, 19);
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

function fmtTickReason(reason) {
  const r = String(reason || '').trim();
  if (!r) return 'ok';
  if (r.startsWith('daily_token_cap_reached')) return 'đã hết ngân sách token hôm nay';
  if (r.startsWith('daily_cycle_cap_reached')) return 'đã đạt giới hạn chu kỳ hôm nay';
  if (r === 'daily_cycle_budget_reserved') return 'các lượt còn lại hôm nay đang chạy';
  if (r === 'active_mission_in_progress') return 'nhường Mission cùng project';
  if (r === 'no_eligible_opportunity') return 'hết cơ hội open';
  if (r === 'lease_busy') return 'đang giữ lock project/slot';
  if (r === 'parallel_slots_full' || r === 'running_at_capacity') return 'đang chạy đủ luồng song song';
  if (r === 'running_active_cycles') return 'đang chạy các vòng hiện tại';
  if (r === 'target_paths_overlap_running') return 'chờ luồng khác nhả file trùng';
  if (r === 'target_paths_overlap_exported') return 'chờ gộp nhánh trùng file';
  if (r === 'target_paths_dirty_in_live_repo') return 'đợi tệp đang sửa, tự thử lại';
  if (r === 'main_unavailable') return 'đợi Git rảnh và main được chọn';
  if (r === 'baseline_head_changed') return 'đang chờ kiểm tra lại main';
  if (r === 'baseline_fix_in_progress') return 'đang xử lý tác vụ sửa lỗi nền duy nhất';
  if (r === 'baseline_failed_awaiting_manual_fix') return 'tạm dừng do lỗi kiểm thử nền';
  if (r === 'draining_for_auto_deploy' || r === 'draining_for_coordinated_deploy') return 'đang hẹn các bên chốt lượt để cùng Deploy';
  if (r === 'auto_synced_and_deployed') return 'đã tự động đồng bộ & reload';
  if (r.startsWith('parallel_dispatched')) return r.replace('parallel_dispatched', 'đã kích hoạt song song');
  return r;
}

export function refreshKaizenNow() {
  if (!kzState.rootEl?.isConnected || kzState.busy) return;
  refreshKaizen();
}

export async function openKaizenCycleDetail(cycleId, liveFallback = null, triggerBtn = null) {
  const cid = String(cycleId || '');
  if (!cid) return;
  const pdata = kzState.projectData || {};
  const cycles = Array.isArray(pdata.cycles) ? pdata.cycles : [];
  const successfulCycles = Array.isArray(pdata.successful_cycles) ? pdata.successful_cycles : [];
  const liveCycles = Array.isArray(kzState.statusData?.live_cycles) ? kzState.statusData.live_cycles : [];
  const cyc = [...cycles, ...successfulCycles].find((c) => String(c.id || '') === cid) || null;
  const live = liveCycles.find((lc) => String(lc.id || '') === cid) || liveFallback || null;
  if (cyc && cyc.council_verdict) {
    openCycleDetailModal(cyc, live);
    return;
  }
  kzState.detail?.abort();
  const controller = new AbortController();
  kzState.detail = controller;
  if (triggerBtn) triggerBtn.disabled = true;
  try {
    const { data } = await kzApi(`/api/kaizen/cycles/${encodeURIComponent(cid)}`, { signal: controller.signal });
    if (controller.signal.aborted) return;
    if (data?.cycle) {
      openCycleDetailModal(data.cycle, live);
    } else if (live) {
      openCycleDetailModal({
        id: live.id,
        status: 'running',
        outcome_class: 'RUNNING',
        axis: live.planning_phase || 'energy',
        summary: `${live.prompt_preview || ''}${live.stage ? `\n\nTiến độ hiện tại: ${live.stage}` : ''}`,
        tokens_used: live.tokens_used || 0,
        started_at: live.started_at || '',
        duration_ms: live.elapsed_ms || 0,
      }, live);
    } else {
      throw new Error(data?.error || 'Không tải được chi tiết chu kỳ');
    }
  } catch (err) {
    if (!controller.signal.aborted) window.toast?.(err.message);
  } finally {
    if (triggerBtn) triggerBtn.disabled = false;
    if (kzState.detail === controller) kzState.detail = null;
  }
}

async function refreshKaizen() {
  const root = kzState.rootEl;
  if (!root?.isConnected) return;
  kzState.refresh?.abort();
  const controller = new AbortController();
  kzState.refresh = controller;
  const { signal } = controller;
  try {
    let { status, data } = await kzApi('/api/kaizen/panel', { signal });
    // Static modules can be updated before the running Python process reloads.
    if (status === 404) {
      const [state, project] = await Promise.all([
        kzApi('/api/kaizen/status', { signal }),
        kzApi('/api/kaizen/projects/factory', { signal }),
      ]);
      data = { ...state.data, project: project.data };
    }
    if (signal.aborted || !root.isConnected || kzState.busy) return;
    if (!data?.ok) throw new Error(data?.error || 'Không lấy được trạng thái Director');
    kzState.statusData = data;
    kzState.scoutData = data.scout;
    kzState.projectData = data.project;
    if (Array.isArray(data.proposals)) {
      kzState.proposalsData = data.proposals;
    }
    renderKaizenPanel();
  } catch (err) {
    if (!signal.aborted && root.isConnected) {
      root.innerHTML = `<div class="card" style="margin-bottom:12px;color:var(--red)">Kaizen UI error: ${esc(err.message)}</div>`;
    }
  } finally {
    if (kzState.refresh === controller) kzState.refresh = null;
  }
}

function renderKaizenHeartbeatLine({ liveCount, maxParallel, dir, tickNote, availRamMb, ramOk }) {
  const isRunning = liveCount > 0;
  return `
    <div class="kz-heartbeat-line">
      <div class="kz-heartbeat-left">
        ${isRunning
          ? '<span class="cp-live-dot is-live"></span>'
          : `<span class="kz-dot ${dir.enabled ? 'is-idle' : 'is-paused'}"></span>`}
        ${isRunning ? `<strong style="color:var(--accent);white-space:nowrap">Đang chạy ${liveCount}/${maxParallel} luồng</strong><span class="kz-sep">·</span>` : ''}
        <span class="mono" style="white-space:nowrap">Nhịp ${esc(fmtShortTime(dir.last_tick_at))}</span>
        ${tickNote ? `<span class="kz-sep">·</span><span class="kz-ellipsis" title="${esc(tickNote)}">${esc(tickNote)}</span>` : ''}
      </div>
      <div class="kz-heartbeat-right">
        ${!ramOk && availRamMb != null ? kzPill(`RAM ${fmtRamGb(availRamMb)}`, 'is-err') : ''}
        ${isRunning ? '<button type="button" class="kz-link-btn" id="kz-jump-live-btn" style="color:var(--accent)">Xem ở Đang chạy ↑</button>' : ''}
      </div>
    </div>
  `;
}

function formatLastSyncMeta(lastDep, lastAutoPush) {
  const depAt = String(lastDep?.deployed_at || '');
  const pushAt = String(lastAutoPush?.at || '');
  const useAutoPush = Boolean(lastAutoPush?.pushed && pushAt && (!depAt || pushAt >= depAt));
  if (useAutoPush) {
    return `Gần nhất ${String(lastAutoPush.sha || '').slice(0, 7) || '—'} · ${lastAutoPush.pushed_remote || 'origin/main'} · ${fmtShortTime(pushAt)}`;
  }
  if (!lastDep) return '';
  const lp = lastDep.git_push || null;
  let targetLabel = 'local reload';
  if (lp?.pushed && lp.pushed_remote) {
    targetLabel = lp.pushed_remote;
  } else if (lastDep.sync_target === 'main' && lp?.main_pushed) {
    targetLabel = 'origin/main';
  } else if (lastDep.sync_target === 'local' || lastDep.requested_by === 'safe_reload_cli') {
    targetLabel = 'local reload';
  } else if (lastDep.sync_target === 'kaizen' && lp?.kaizen_pushed) {
    targetLabel = lp.kaizen_remote || 'origin/kaizen/live';
  }
  return `Gần nhất ${String(lastDep.sha || '').slice(0, 7) || '—'} · ${targetLabel} · ${fmtShortTime(depAt)}`;
}

function renderGitSyncBar({
  showSyncBox,
  hasOrigin,
  kaizenBranchLabel,
  mainAheadCnt,
  gitSync,
  isAutoSyncMode,
  pendingExportedCnt,
  conflictExportedCnt,
  isDrainingMain,
  deployCoord,
  deploySyncTarget,
  deployWaiting,
  dirtyCnt,
  lastDep,
  lastAutoPush,
  successfulCycles,
  actionableSyncCycles,
}) {
  if (!showSyncBox) return '';
  const lastPush = lastDep?.git_push || null;
  const depAt = String(lastDep?.deployed_at || '');
  const pushAt = String(lastAutoPush?.at || '');
  const activePushError = (lastAutoPush?.error && (!depAt || pushAt >= depAt))
    ? String(lastAutoPush.error)
    : String(lastPush?.error || '');
  const needsReload = Boolean(gitSync.needs_reload);
  const dirtyRuntimePaths = Array.isArray(gitSync.dirty_runtime_paths) ? gitSync.dirty_runtime_paths : [];
  const dirtyRuntimeCnt = Number(gitSync.dirty_runtime_count ?? dirtyRuntimePaths.length ?? 0);
  const needsAction = Boolean(pendingExportedCnt > 0 || (hasOrigin && mainAheadCnt > 0) || needsReload || isDrainingMain || activePushError);
  const hasAttention = Boolean(
    conflictExportedCnt > 0 || pendingExportedCnt > 0 || deployCoord.active || actionableSyncCycles.length > 0 || activePushError || (needsReload && dirtyRuntimeCnt > 0)
  );
  const mergedCount = successfulCycles.filter((c) => c.status === 'merged').length;
  const hasBlockingField = gitSync.blocking_dirty_count !== undefined || Array.isArray(gitSync.blocking_dirty_paths);
  const blockingDirtyPaths = Array.isArray(gitSync.blocking_dirty_paths)
    ? gitSync.blocking_dirty_paths
    : (hasBlockingField ? [] : (gitSync.dirty_paths || []));
  const blockingDirtyCnt = gitSync.blocking_dirty_count !== undefined
    ? Number(gitSync.blocking_dirty_count || 0)
    : blockingDirtyPaths.length;
  const lastMeta = formatLastSyncMeta(lastDep, lastAutoPush);

  let mainPillHtml = '';
  if (hasOrigin || pendingExportedCnt > 0) {
    if (pendingExportedCnt === 0 && mainAheadCnt === 0 && gitSync.main_remote_exists) {
      mainPillHtml = kzPill('main ✓', 'is-ok');
    } else if (pendingExportedCnt > 0) {
      mainPillHtml = kzPill(
        `main: ${pendingExportedCnt} chờ gộp${mainAheadCnt > 0 ? ` · +${mainAheadCnt} commit` : ''}`,
        'is-warn'
      );
    } else if (activePushError) {
      mainPillHtml = kzPill(`main: +${mainAheadCnt} · push lỗi`, 'is-err');
    } else if (isAutoSyncMode) {
      mainPillHtml = kzPill(`main: +${mainAheadCnt} · tự đẩy`, 'is-cyan');
    } else {
      mainPillHtml = kzPill(`main: ${mainAheadCnt > 0 ? `+${mainAheadCnt} commit` : 'chờ sync'}`, 'is-warn');
    }
  }

  let reloadPillHtml = '';
  if (needsReload) {
    if (dirtyRuntimeCnt > 0) {
      reloadPillHtml = kzPill(`Chờ reload (${dirtyRuntimeCnt} file đang sửa)`, 'is-warn');
    } else if (isAutoSyncMode) {
      reloadPillHtml = kzPill('Chờ reload tự động', 'is-cyan');
    } else {
      reloadPillHtml = kzPill('Cần reload', 'is-warn');
    }
  }

  const isQuietAutoBtn = Boolean(isAutoSyncMode && pendingExportedCnt === 0 && !activePushError && !conflictExportedCnt);
  let actionLabel = '';
  if (isDrainingMain) {
    actionLabel = 'Đang đồng bộ main...';
  } else if (pendingExportedCnt > 0) {
    actionLabel = `Merge tổng → main (${pendingExportedCnt}${mainAheadCnt > 0 ? ` · +${mainAheadCnt}` : ''})`;
  } else if (activePushError) {
    actionLabel = 'Thử sync lại';
  } else if (mainAheadCnt > 0 && needsReload) {
    actionLabel = isQuietAutoBtn ? 'Sync & Reload' : `Deploy & Push origin/main (${mainAheadCnt})`;
  } else if (mainAheadCnt > 0) {
    actionLabel = isQuietAutoBtn ? 'Push ngay' : `Deploy & Push origin/main (${mainAheadCnt})`;
  } else if (needsReload) {
    actionLabel = 'Reload ngay';
  }

  return `
    <div class="kz-sync-bar ${conflictExportedCnt > 0 || activePushError ? 'is-err' : (hasAttention ? 'is-attention' : '')}">
      <div class="kz-sync-head">
        <div class="kz-sync-left">
          <span class="kz-sync-label">Git Sync</span>
          ${deployCoord.active && deploySyncTarget === 'kaizen' ? kzPill(kaizenBranchLabel, 'is-cyan') : ''}
          ${mainPillHtml}
          ${reloadPillHtml}
          ${conflictExportedCnt > 0 ? kzPill(`⚠ ${conflictExportedCnt} xung đột`, 'is-err') : ''}
          ${lastMeta ? `<span class="mono kz-sync-meta">${esc(lastMeta)}</span>` : ''}
        </div>
        <div class="kz-sync-right">
          ${mergedCount > 0 ? `
            <button type="button" class="kz-link-btn" id="kz-jump-merged-btn" title="Xem danh sách các chu kỳ tối ưu thành công">
              ${mergedCount} đã gộp →
            </button>
          ` : ''}
          ${needsAction && actionLabel ? `
            <button
              type="button"
              class="btn btn-xs ${isQuietAutoBtn ? '' : 'btn-primary'}"
              id="kz-sync-merge-main-btn"
              ${(kzState.busy || isDrainingMain) ? 'disabled' : ''}
              title="Mở lượt nghỉ đồng bộ: đợi các luồng đang chạy chốt xong → gộp (nếu có) → push origin/main &amp; reload server"
            >${esc(actionLabel)}</button>
          ` : ''}
        </div>
      </div>

      ${deployCoord.active ? `
        <div class="kz-sync-notice is-cyan mono">
          🚦 Lượt nghỉ đồng bộ (${deploySyncTarget === 'main' ? 'Sync origin/main · Reload' : 'Deploy · Push origin/kaizen'}) — ${deployWaiting.length ? `chờ ${esc(deployWaiting.join(', '))} chốt lượt` : 'tất cả đã nghỉ, đang đồng bộ...'}
        </div>
      ` : ''}

      ${activePushError ? `
        <div class="kz-sync-notice is-err mono">
          ⚠ Push lỗi: ${esc(activePushError)}
        </div>
      ` : ''}

      ${needsReload && dirtyRuntimeCnt > 0 && pendingExportedCnt === 0 ? `
        <div class="kz-sync-notice is-warn mono">
          ⏸ Tạm hoãn tự động reload vì đang có ${dirtyRuntimeCnt} file runtime chưa commit (${esc(dirtyRuntimePaths.slice(0, 3).join(', '))}) — commit khi xong hoặc bấm Reload ngay.
        </div>
      ` : ''}

      ${blockingDirtyCnt > 0 && pendingExportedCnt > 0 ? `
        <div class="kz-sync-notice is-warn mono">
          ⚠ Trùng ${blockingDirtyCnt} file chưa commit với nhánh chờ gộp (${esc(blockingDirtyPaths.slice(0, 3).join(', '))}) — cần commit/stash các file trùng này trước khi gộp vào main.
        </div>
      ` : (dirtyCnt > 0 && pendingExportedCnt > 0 ? `
        <div class="kz-sync-notice is-cyan mono">
          ℹ Repo có ${dirtyCnt} file WIP chưa commit (${esc((gitSync.dirty_paths || []).slice(0, 3).join(', '))}) không trùng nhánh Kaizen — có thể bấm Merge tổng → main an toàn (giữ nguyên WIP).
        </div>
      ` : '')}

      ${actionableSyncCycles.length ? `
        <div class="kz-list kz-sync-list">
          ${actionableSyncCycles.map((c) => {
            const isConflict = c.status === 'exported' && c.approval_status === 'merge_conflict';
            const roundsDone = Number(c.rounds_completed ?? c.council_verdict?.rounds_completed ?? 0);
            const parsed = parseTaskTitle(c.summary || '—');
            return `
              <div class="kz-row ${isConflict ? 'is-err' : 'is-awaiting'} kz-row-clickable" data-row-cycle-id="${esc(c.id)}">
                <div class="kz-row-main">
                  <div class="kz-row-top">
                    ${isConflict ? kzPill('⚠ Conflict', 'is-err') : cycleBadge(c.status, c.outcome_class)}
                    ${axisBadge(c.axis)}
                    ${roundsDone > 1 ? kzPill(`${roundsDone} vòng`, 'is-cyan') : ''}
                    ${c.exported_branch ? `<span class="mono kz-branch-tag">${esc(c.exported_branch)}</span>` : ''}
                    ${c.pr_url ? `<a href="${esc(c.pr_url)}" target="_blank" rel="noopener noreferrer" class="mono kz-branch-link">PR ↗</a>` : ''}
                  </div>
                  <div class="kz-row-sub">${esc(parsed.title)}</div>
                </div>
                <div class="kz-row-end">
                  <span class="mono kz-metric-tok">${fmtTokens(c.tokens_used)} tok</span>
                  ${isConflict ? `
                    <button type="button" class="btn btn-xs btn-primary kz-requeue-conflict-btn" data-cycle-id="${esc(c.id)}" ${kzState.busy ? 'disabled' : ''} title="Xóa nhánh cũ bị conflict và mở lại cơ hội chạy sạch trên HEAD mới">Chạy lại</button>
                    <button type="button" class="btn btn-xs kz-reject-conflict-btn" data-cycle-id="${esc(c.id)}" ${kzState.busy ? 'disabled' : ''} title="Bỏ qua nhánh bị conflict">Bỏ qua</button>
                  ` : ''}
                  <button type="button" class="btn btn-xs kz-view-cycle-btn" data-cycle-id="${esc(c.id)}">Chi tiết</button>
                </div>
              </div>
            `;
          }).join('')}
        </div>
      ` : ''}
    </div>
  `;
}

function renderCyclesTab({ completedCycles, successfulCycles, liveById, renderNow = new Date() }) {
  const counts = {
    all: completedCycles.length,
    success: successfulCycles.length,
    needs_revision: completedCycles.filter((c) => resolveOutcomeClass(c) === 'NEEDS_REVISION').length,
    rejected: completedCycles.filter((c) => ['REJECTED', 'ROLLED_BACK'].includes(resolveOutcomeClass(c))).length,
    infra: completedCycles.filter((c) => ['INFRA_ERROR', 'GATEWAY_UNAVAILABLE', 'BASELINE_FAILED', 'DEFERRED'].includes(resolveOutcomeClass(c))).length,
    cancelled: completedCycles.filter((c) => resolveOutcomeClass(c) === 'CANCELLED').length,
  };

  // Keep active filter valid; if user had old 'running' filter, reset cleanly to 'all'.
  if (!Object.prototype.hasOwnProperty.call(counts, kzState.cycleFilter)) {
    kzState.cycleFilter = 'all';
  }

  const filtered = (() => {
    if (kzState.cycleFilter === 'success') return successfulCycles;
    if (kzState.cycleFilter === 'needs_revision') return completedCycles.filter((c) => resolveOutcomeClass(c) === 'NEEDS_REVISION');
    if (kzState.cycleFilter === 'rejected') return completedCycles.filter((c) => ['REJECTED', 'ROLLED_BACK'].includes(resolveOutcomeClass(c)));
    if (kzState.cycleFilter === 'infra') return completedCycles.filter((c) => ['INFRA_ERROR', 'GATEWAY_UNAVAILABLE', 'BASELINE_FAILED', 'DEFERRED'].includes(resolveOutcomeClass(c)));
    if (kzState.cycleFilter === 'cancelled') return completedCycles.filter((c) => resolveOutcomeClass(c) === 'CANCELLED');
    return completedCycles;
  })();

  const filterDefs = [
    { k: 'all', label: 'Tất cả', count: counts.all, always: true },
    { k: 'success', label: 'Thành công', count: counts.success, always: true },
    { k: 'needs_revision', label: 'Cần sửa', count: counts.needs_revision, always: false },
    { k: 'rejected', label: 'Từ chối', count: counts.rejected, always: false },
    { k: 'infra', label: 'Lỗi HT', count: counts.infra, always: false },
    { k: 'cancelled', label: 'Đã hủy', count: counts.cancelled, always: false },
  ].filter((f) => f.always || f.count > 0 || kzState.cycleFilter === f.k);

  return `
    <div class="kz-subbar">
      <div class="kz-filter-group" role="group" aria-label="Lọc trạng thái chu kỳ">
        ${filterDefs.map((f) => `
          <button
            type="button"
            class="kz-filter-chip ${kzState.cycleFilter === f.k ? 'is-active' : ''}"
            data-filter="${f.k}"
            aria-pressed="${kzState.cycleFilter === f.k ? 'true' : 'false'}"
          >${esc(f.label)} <span class="mono">${f.count}</span></button>
        `).join('')}
      </div>
      <span class="mono kz-subbar-hint">Hiển thị ${filtered.length} chu kỳ</span>
    </div>
    <div class="kz-scroll-list kz-list" data-kz-scroll="cycles">
      ${filtered.map((c) => {
        const live = liveById.get(String(c.id || ''));
        const cTok = live
          ? Math.max(Number(c.tokens_used || 0), Number(live.tokens_used || 0), Number(live.estimated_stream_tokens || 0))
          : Number(c.tokens_used || 0);
        const cSummaryRaw = c.summary || c.rollback_reason || '—';
        const parsed = parseTaskTitle(cSummaryRaw);
        const roundsDone = Number(c.rounds_completed ?? c.council_verdict?.rounds_completed ?? 0);
        const hasDetail = Boolean(
          c.has_review || c.council_verdict?.pre_critique
          || (Array.isArray(c.council_verdict?.debate_transcript) && c.council_verdict.debate_transcript.length)
          || (Array.isArray(c.council_verdict?.votes) && c.council_verdict.votes.length)
          || (cSummaryRaw && cSummaryRaw.length > 100)
          || c.exported_branch
        );
        const isConflict = c.status === 'exported' && c.approval_status === 'merge_conflict';
        const awaitingMerge = c.status === 'exported' && c.exported_branch && !['approved_merged', 'rejected', 'merge_conflict', 'requeued_after_conflict'].includes(c.approval_status);
        const rowCls = isConflict ? 'is-err' : (awaitingMerge ? 'is-awaiting' : (c.status === 'merged' ? 'is-merged' : ''));
        const shaLabel = c.merged_sha ? String(c.merged_sha).slice(0, 7) : String(c.id || '').slice(-7);
        const startIso = c.started_at || c.created_at || '';
        const startLabel = fmtCycleStart(startIso, renderNow);
        const durMs = resolveCycleDurationMs(c, live);
        const durLabel = durMs != null ? fmtDuration(durMs) : '';
        const timingTitle = fmtCycleTimingTitle({
          startedAt: startIso,
          finishedAt: c.finished_at,
          durationMs: durMs,
        });
        const timingParts = [
          startLabel ? `<time datetime="${esc(startIso)}">${esc(startLabel)}</time>` : '',
          durLabel ? esc(durLabel) : '',
        ].filter(Boolean);
        return `
          <div class="kz-row ${rowCls} ${hasDetail ? 'kz-row-clickable' : ''}" ${hasDetail ? `data-row-cycle-id="${esc(c.id)}"` : ''}>
            <div class="kz-row-main">
              <div class="kz-row-top">
                ${isConflict ? kzPill('⚠ Conflict', 'is-err') : cycleBadge(c.status, c.outcome_class)}
                ${axisBadge(c.axis)}
                ${roundsDone > 1 ? kzPill(`${roundsDone}v`, 'is-cyan') : ''}
                ${c.checkpoint_path ? kzPill('ckpt', 'is-warn', 'Checkpoint saved') : ''}
                ${c.resumed_from_cycle_id ? kzPill('resumed', 'is-cyan') : ''}
                ${c.pushed_remote ? kzPill(`↑ ${c.pushed_remote}`, c.pushed_remote === 'origin/main' ? 'is-ok' : 'is-cyan') : ''}
                ${c.exported_branch ? `<span class="mono kz-branch-tag" title="${esc(c.exported_branch)}">${esc(c.exported_branch)}</span>` : ''}
                ${c.pr_url ? `<a href="${esc(c.pr_url)}" target="_blank" rel="noopener noreferrer" class="mono kz-branch-link">PR ↗</a>` : ''}
                ${renderTaskTags(parsed.tags)}
              </div>
              <div class="kz-row-summary">${esc(parsed.title)}</div>
            </div>
            <div class="kz-row-end">
              <div class="kz-metric-stack">
                <span class="mono kz-metric-meta">${fmtTokens(cTok)} tok · ${esc(shaLabel)}</span>
                ${timingParts.length ? `<span class="mono kz-metric-timing"${timingTitle ? ` title="${esc(timingTitle)}"` : ''}>${timingParts.join(' · ')}</span>` : ''}
              </div>
              ${hasDetail ? `<button type="button" class="btn btn-xs kz-view-cycle-btn" data-cycle-id="${esc(c.id)}">Chi tiết</button>` : ''}
            </div>
          </div>
        `;
      }).join('') || '<div class="kz-empty">Không có chu kỳ nào trong bộ lọc này.</div>'}
    </div>
  `;
}

function renderQueueTab({ queuedOpps, liveCycles, backlogStatus, blocked, total }) {
  const waitLabels = {
    target_paths_dirty_in_live_repo: 'Chờ commit',
    target_paths_overlap_exported: 'Chờ duyệt nhánh',
    target_paths_overlap_running: 'Trùng file đang chạy',
    target_paths_reserved: 'Giữ chỗ cho lỗi ưu tiên',
  };
  let openRank = 0;
  return `
    <div class="kz-subbar">
      <span class="kz-subbar-hint">
        ${liveCycles.length > 0
          ? `Đang thực thi ${liveCycles.length} tác vụ ở mục Đang chạy · Xếp hạng kế tiếp theo ưu tiên &amp; ROI`
          : 'Sắp xếp tự động theo pha ưu tiên, retry tier và ROI dự kiến'}
      </span>
      <span class="mono kz-subbar-hint">${queuedOpps.length < total ? `Hiển thị ${queuedOpps.length}/${total}` : total} tác vụ chờ</span>
    </div>
    <div class="kz-scroll-list kz-list" data-kz-scroll="queue">
      ${queuedOpps.map((o) => {
        let queuePill = '';
        const reason = blocked[o.id];
        if (waitLabels[reason]) {
          queuePill = kzPill(waitLabels[reason], 'is-warn', fmtTickReason(reason));
        } else if (o.next_batch) {
          queuePill = kzPill('Đợt sau');
        } else if (backlogStatus.phase === 'meta_kaizen' && !o.meta_kaizen) {
          queuePill = kzPill('Factory');
        } else {
          openRank += 1;
          queuePill = kzPill(openRank === 1 ? 'Next #1' : `#${openRank}`, openRank === 1 ? 'is-ok' : '');
        }
        const parsed = parseTaskTitle(o.title || '');
        const paths = Array.isArray(o.target_paths) ? o.target_paths : [];
        const pathLabel = paths.length ? `${paths[0]}${paths.length > 1 ? ` +${paths.length - 1}` : ''}` : '';
        return `
          <div class="kz-row">
            <div class="kz-row-main">
              <div class="kz-row-line">
                <span class="kz-badges">${queuePill}${backlogStatus.scheduler_mode === "active" && Number.isInteger(o.priority_tier) ? kzPill("P" + o.priority_tier) : ""}${axisBadge(o.axis)}</span>
                <span class="kz-row-title" title="${esc(o.title || '')}">${esc(parsed.title)}</span>
              </div>
              <div class="kz-row-meta-line">
                ${renderTaskTags(parsed.tags)}
                <span class="kz-row-sub mono">ROI ${Number(o.roi_score || 0).toFixed(1)} · +${Number(o.expected_gain_pct || 0).toFixed(1)}% · ~${fmtTokens(o.estimated_tokens)} tok${pathLabel ? ` · ${esc(pathLabel)}` : ''}</span>
              </div>
            </div>
          </div>
        `;
      }).join('') || '<div class="kz-empty">Hàng đợi sắp chạy hiện trống.</div>'}
    </div>
  `;
}

function renderProposalsTab({ proposals, activeProjects, proposalCounts }) {
  const allProps = Array.isArray(proposals) ? proposals : [];
  const stateFilter = kzState.proposalStateFilter || 'pending_approval';
  const projFilter = kzState.proposalProjectFilter || 'all';

  const projectOptions = Array.from(new Set([
    'factory',
    ...(Array.isArray(activeProjects) ? activeProjects : []),
    ...allProps.map((p) => String(p.project_slug || '')).filter(Boolean),
  ]));

  const byProj = projFilter === 'all'
    ? allProps
    : allProps.filter((p) => String(p.project_slug || '') === projFilter);

  const countByState = {
    pending_approval: byProj.filter((p) => p.state === 'pending_approval').length,
    promoted: byProj.filter((p) => p.state === 'promoted' || p.state === 'approved').length,
    rejected: byProj.filter((p) => p.state === 'rejected').length,
    expired: byProj.filter((p) => p.state === 'expired').length,
    all: byProj.length,
  };

  const filtered = byProj.filter((p) => {
    if (stateFilter === 'all') return true;
    if (stateFilter === 'promoted') return p.state === 'promoted' || p.state === 'approved';
    return p.state === stateFilter;
  });

  const stateLabels = {
    pending_approval: { label: 'Chờ duyệt', tone: 'is-warn' },
    approved: { label: 'Đã duyệt', tone: 'is-ok' },
    promoted: { label: 'Đã vào hàng đợi', tone: 'is-ok' },
    rejected: { label: 'Đã từ chối', tone: 'is-err' },
    expired: { label: 'Cũ / Hết hạn', tone: '' },
  };

  const stateChips = [
    { k: 'pending_approval', label: 'Chờ duyệt', count: countByState.pending_approval },
    { k: 'promoted', label: 'Đã duyệt', count: countByState.promoted },
    { k: 'rejected', label: 'Từ chối', count: countByState.rejected },
    { k: 'expired', label: 'Hết hạn', count: countByState.expired },
    { k: 'all', label: 'Tất cả', count: countByState.all },
  ].filter((c) => c.k === 'pending_approval' || c.k === 'all' || c.count > 0 || stateFilter === c.k);

  return `
    <div class="kz-subbar" style="flex-wrap:wrap;gap:8px">
      <div class="kz-filter-group" role="group" aria-label="Lọc trạng thái đề xuất">
        ${stateChips.map((c) => `
          <button
            type="button"
            class="kz-prop-state-chip kz-filter-chip ${stateFilter === c.k ? 'is-active' : ''}"
            data-prop-state="${c.k}"
            aria-pressed="${stateFilter === c.k ? 'true' : 'false'}"
          >${esc(c.label)} <span class="mono">${c.count}</span></button>
        `).join('')}
      </div>
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
        <select id="kz-prop-project-filter" class="input-dark" style="min-width:130px;font-size:11.5px;padding:3px 8px" aria-label="Lọc dự án đề xuất">
          <option value="all" ${projFilter === 'all' ? 'selected' : ''}>Tất cả dự án</option>
          ${projectOptions.map((slug) => `<option value="${esc(slug)}" ${projFilter === slug ? 'selected' : ''}>${esc(slug)}</option>`).join('')}
        </select>
        <button type="button" class="btn btn-xs" id="kz-scan-projects-btn" ${kzState.busy ? 'disabled' : ''} title="Quét read-only 0-token các dự án active để tìm đề xuất theo pattern">
          🔍 Quét đề xuất
        </button>
      </div>
    </div>
    <div style="font-size:11px;color:var(--muted);padding:0 2px 8px">
      Tier 1 (fix bug · tốc độ · gộp logic trùng) chạy tự động an toàn. Tier 2 (thêm tính năng · fallback · pattern liên dự án) nằm tại đây (0 token cho đến khi bạn bấm <strong>Duyệt</strong>).
    </div>
    <div class="kz-scroll-list kz-list" data-kz-scroll="proposals">
      ${filtered.map((p) => {
        const stMeta = stateLabels[p.state] || { label: p.state || 'pending', tone: '' };
        const parsed = parseTaskTitle(p.title || '');
        const paths = Array.isArray(p.target_paths) ? p.target_paths : [];
        const pathLabel = paths.length ? `${paths[0]}${paths.length > 1 ? ` +${paths.length - 1}` : ''}` : '';
        const isPending = p.state === 'pending_approval';
        const canReopen = p.state === 'rejected' || p.state === 'expired';
        return `
          <div class="kz-row kz-proposal-row" data-proposal-id="${esc(p.id)}">
            <div class="kz-row-main">
              <div class="kz-row-top">
                ${kzPill(p.project_slug || 'factory', 'is-accent')}
                ${kzPill(stMeta.label, stMeta.tone)}
                ${axisBadge(p.axis)}
                ${p.pattern_id ? kzPill(p.pattern_id, 'is-cyan') : kzPill(p.category || 'proposal', '')}
                <span class="mono kz-subbar-hint">v${Number(p.version || 1)}</span>
                ${renderTaskTags(parsed.tags)}
              </div>
              <div class="kz-row-title" title="${esc(p.title || '')}">${esc(parsed.title)}</div>
              ${p.rationale || p.description ? `<div class="kz-row-summary">${esc(p.rationale || p.description)}</div>` : ''}
              ${p.acceptance_check ? `<div class="kz-row-sub" style="color:var(--cyan)">Nghiệm thu: ${esc(p.acceptance_check)}</div>` : ''}
              <div class="kz-row-meta-line">
                <span class="kz-row-sub mono">ROI ${Number(p.roi_score || 0).toFixed(1)} · +${Number(p.expected_gain_pct || 0).toFixed(1)}% · ~${fmtTokens(p.estimated_tokens)} tok${pathLabel ? ` · ${esc(pathLabel)}` : ''}</span>
                ${p.decision_reason ? `<span class="kz-row-sub mono">· ${esc(p.decision_actor || '')}: ${esc(p.decision_reason)}</span>` : ''}
              </div>
            </div>
            <div class="kz-row-end" style="gap:6px">
              ${isPending ? `
                <button type="button" class="btn btn-xs btn-primary kz-approve-proposal-btn" data-proposal-id="${esc(p.id)}" data-proposal-version="${Number(p.version || 1)}" ${kzState.busy ? 'disabled' : ''}>✓ Duyệt</button>
                <button type="button" class="btn btn-xs kz-reject-proposal-btn" data-proposal-id="${esc(p.id)}" data-proposal-version="${Number(p.version || 1)}" ${kzState.busy ? 'disabled' : ''}>✕ Từ chối</button>
              ` : ''}
              ${canReopen ? `
                <button type="button" class="btn btn-xs kz-reopen-proposal-btn" data-proposal-id="${esc(p.id)}" ${kzState.busy ? 'disabled' : ''}>↺ Mở lại</button>
              ` : ''}
            </div>
          </div>
        `;
      }).join('') || '<div class="kz-empty">Không có đề xuất nào trong bộ lọc hiện tại. Bấm "Quét đề xuất" để rà soát các dự án active (0 token).</div>'}
    </div>
  `;
}

function renderDirectorFeedback(data) {
  if (!data) return '';
  const stats = data.reflection?.window || {};
  const labels = {
    pending_verification: 'Chờ xác minh', verified: 'Đã xác minh lỗi', stale: 'Cần kiểm tra lại',
    pending_recheck: 'Chờ kiểm tra bản sửa', telemetry_gap: 'Thiếu dữ liệu', unknown: 'Chưa kết luận',
    pattern_reference: 'Tham khảo', benefit: 'Có lợi ích', unadopted: 'Đã từ chối',
  };
  const table = (head, rows) => rows.length ? `
    <div style="overflow:auto;max-height:230px">
      <table style="width:100%;text-align:left;font-size:12px">
      <thead><tr>${head.map(v => `<th>${esc(v)}</th>`).join('')}</tr></thead>
      <tbody>${rows.map(row => `<tr>${row.map(v => `<td>${esc(String(v ?? '—'))}</td>`).join('')}</tr>`).join('')}</tbody>
      </table>
    </div>` : '<div class="kz-empty">Chưa có dữ liệu</div>';
  return `<div class="kz-system-block">
    <div class="kz-col-title">Hiệu quả Director · tối đa 200 vòng gần nhất trong 14 ngày</div>
    <div class="kz-signal-row">
      ${kzPill(`${stats.verified || 0}/${stats.cycles || 0} vòng đã gộp và kiểm chứng`, 'is-cyan')}
      ${kzPill(`${stats.retry_cycles || 0} lượt chạy lại`)}
      ${kzPill(`${stats.tokens_per_verified == null ? '—' : fmtTokens(stats.tokens_per_verified)} token mỗi kết quả`)}
    </div>
    ${table(['Dự án','Vấn đề','Phạm vi','Trạng thái','Tái phát'], (data.findings || []).map(r =>
      [r.slug,r.category,r.target_path,labels[r.state] || r.state,r.recurrence_count]))}
    <details><summary>Rà soát chủ động theo luồng</summary>
      ${table(['Luồng','Lần rà soát gần nhất','Số lượt','Đề xuất mới ở lượt cuối'], (data.workflows || []).map(r =>
        [r.workflow,fmtFullDateTime(r.requested_at) || 'Chưa rà soát',r.attempts,r.queued]))}
    </details>
    <details><summary>Nguyên nhân thường gặp và kết quả cải tiến</summary>
      ${table(['Nguyên nhân','Số lượt'], data.reflection?.frequent || [])}
      ${table(['Nhóm','Nguyên nhân','Trước','Sau'], (data.reflection?.comparisons || []).map(r =>
        [r.category,r.reason,`${r.baseline.failures}/${r.baseline.cycles}`,r.after ? `${r.after.failures}/${r.after.cycles}` : 'Đang đo']))}
    </details>
    <details><summary>Resource trong 30 ngày · theo dự án và loại tác vụ</summary>
      ${table(['Dự án','Luồng','Resource','Đề xuất','Đánh giá','Thử','Đọc','Chạy','Áp dụng','Task đạt','Thiếu','Nhận định'],
        (data.resources || []).map(r => [r.project,r.surface,r.resource,r.suggested,r.evaluated,r.trials,r.patterns,
          r.executed,r.applied,r.verified,r.gaps,labels[r.decision] || r.decision]))}
    </details>
  </div>`;
}

function renderSystemTab({ missionGoal, sigCounts, dir, snap, slotMatrix, scout, scoutRuns, watchlist, knowledgeRadar, knowledgeItems }) {
  const watchlistCount = Number(scout.watchlist_count ?? watchlist.length ?? 0);
  const knowledgeTotal = Number(knowledgeRadar.total_items || knowledgeItems.length || 0);
  return `
    <div class="kz-system-body">
      ${renderDirectorFeedback(kzState.statusData.director_feedback)}
      <div class="kz-system-block">
        <div class="kz-col-head">
          <span class="kz-col-title">3D Frontier &amp; Tín hiệu nguồn</span>
          <span class="mono kz-subbar-hint">Last Audit: ${esc(dir.last_self_audit_at ? fmtShortTime(dir.last_self_audit_at) : 'chưa chạy')}</span>
        </div>
        <div class="kz-goal-text">${esc(missionGoal)}</div>
        <div class="kz-signal-row">
          ${kzPill(`Sessions: ${Number(sigCounts.sessions_total || 0)} (${Number(sigCounts.factory_plans_count || 0)} plans)`, 'is-cyan')}
          ${kzPill(`Feedback: ${Number(sigCounts.human_feedback_count || 0) + Number(sigCounts.human_friction_count || 0)}`, 'is-accent')}
          ${kzPill(`Errors: ${Number(sigCounts.failed_runs_count || 0)} runs · ${Number(sigCounts.open_findings_count || 0)} findings`, Number(sigCounts.failed_runs_count || 0) > 0 ? 'is-warn' : '')}
          ${kzPill(`Missions: ${Number(sigCounts.website_missions_count || 0)}`, 'is-ok')}
          ${scout.backend_metrics?.missions ? kzPill(`Backend · ${Number(scout.backend_metrics.integrated)}/${Number(scout.backend_metrics.missions)} Mission tích hợp · ${Number(scout.backend_metrics.coverage_pct)}% yêu cầu · ${Number(scout.backend_metrics.cache_hits || 0)} lượt dùng lại kết quả`, '') : ''}
        </div>
        ${snap ? `
          <div class="kz-axis-grid">
            <div class="kz-item">
              <div style="margin-bottom:4px">${axisBadge('space')}</div>
              <div class="mono" style="font-size:11.5px">LOC: <strong>${snap.effective_loc}</strong> (${snap.source_files_count} files)</div>
              <div class="mono" style="font-size:11px;color:var(--muted)">Bundle: ${Number(snap.bundle_size_kb || 0).toFixed(1)} KB · Deps: ${snap.dependency_count}</div>
            </div>
            <div class="kz-item">
              <div style="margin-bottom:4px">${axisBadge('time')}</div>
              <div class="mono" style="font-size:11.5px">Test: <strong>${snap.test_ms != null ? snap.test_ms + 'ms' : '—'}</strong> · P95: ${snap.http_p95_ms != null ? snap.http_p95_ms + 'ms' : '—'}</div>
              <div class="mono" style="font-size:11px;color:var(--muted)">Hotspots: <strong>${snap.perf_hotspots_count}</strong></div>
            </div>
            <div class="kz-item">
              <div style="margin-bottom:4px">${axisBadge('energy')}</div>
              <div class="mono" style="font-size:11.5px">Context: <strong>${fmtTokens(snap.context_tokens_est)}</strong> tok</div>
              <div class="mono" style="font-size:11px;color:var(--muted)">Tests: <span style="color:var(--green)">${snap.test_passed} pass</span> / ${snap.test_failed} fail</div>
            </div>
          </div>
        ` : '<div class="kz-empty">Chưa có 3D Baseline Snapshot.</div>'}
      </div>

      <div class="kz-resource-link-bar">
        <div class="kz-resource-link-meta">
          <strong style="font-size:12px">Resources &amp; Tech Radar</strong>
          <span class="mono kz-subbar-hint">
            ${slotMatrix.length} Capability Slots · ${watchlistCount} Watchlist · ${knowledgeTotal} Knowledge Radar${scoutRuns.length ? ` · Scout: ${esc(scoutRuns[0].status)}` : ''}
          </span>
        </div>
        <div class="kz-resource-link-actions">
          <button type="button" class="btn btn-xs" data-kz-open-resources="discovery">Discovery &amp; Radar ↗</button>
          <button type="button" class="btn btn-xs" data-kz-open-resources="slots">Capability Slots ↗</button>
        </div>
      </div>
    </div>
  `;
}

function renderKaizenPanel() {
  const el = kzState.rootEl;
  if (!el || !kzState.statusData) return;

  const scrollMap = new Map();
  el.querySelectorAll('[data-kz-scroll]').forEach((node) => {
    scrollMap.set(node.getAttribute('data-kz-scroll'), node.scrollTop);
  });

  const dir = kzState.statusData.director || {};
  const pdata = kzState.projectData || {};
  const snap = pdata.frontier_snapshot || null;
  const opps = Array.isArray(pdata.opportunities) ? pdata.opportunities : [];
  const activeOpps = opps.filter((o) => ['running', 'open'].includes(o.status));
  const queuedOpps = activeOpps.filter((o) => String(o.status || 'open').toLowerCase() !== 'running');

  const cycles = Array.isArray(pdata.cycles) ? pdata.cycles : [];
  const successfulCycles = Array.isArray(pdata.successful_cycles)
    ? pdata.successful_cycles
    : cycles.filter((c) => c.status === 'exported' || c.status === 'merged');
  const statusCounts = pdata.cycle_status_counts || {};
  const outcomeCounts = pdata.cycle_outcome_counts || kzState.statusData.outcome_counts || {};
  const hasOutcomeCounts = Object.values(outcomeCounts).some((v) => Number(v || 0) > 0);
  const countMerged = hasOutcomeCounts ? Number(outcomeCounts.MERGED || 0) : Number(statusCounts.merged || 0);
  const countVerified = hasOutcomeCounts ? Number(outcomeCounts.VERIFIED || 0) : Number(statusCounts.exported || 0);
  const countTrueRejected = hasOutcomeCounts
    ? Number((outcomeCounts.REJECTED || 0) + (outcomeCounts.ROLLED_BACK || 0))
    : Number((statusCounts.discarded || 0) + (statusCounts.rolled_back || 0));
  const countNeedsRevision = hasOutcomeCounts ? Number(outcomeCounts.NEEDS_REVISION || 0) : 0;
  const countInfraOrGateway = hasOutcomeCounts
    ? Number((outcomeCounts.INFRA_ERROR || 0) + (outcomeCounts.GATEWAY_UNAVAILABLE || 0) + (outcomeCounts.BASELINE_FAILED || 0))
    : Number(statusCounts.failed || 0);
  const directResolvedCnt = Number(pdata.direct_resolved_count ?? kzState.statusData.direct_resolved_count ?? 0);
  const baselineHealth = pdata.baseline_health || kzState.statusData.baseline_health || {};
  const baselineFailed = String(baselineHealth.status || '').toLowerCase() === 'failed';

  const liveCycles = Array.isArray(kzState.statusData.live_cycles) ? kzState.statusData.live_cycles : [];
  const liveById = new Map(liveCycles.map((lc) => [String(lc.id || ''), lc]));

  // Deduplicate: exclude currently-live cycles from the history list since they live in the unified Đang chạy card.
  const completedCycles = cycles.filter((c) => !liveById.has(String(c.id || '')) && resolveOutcomeClass(c) !== 'RUNNING');

  const scout = kzState.scoutData || {};
  const slotMatrix = Array.isArray(scout.slot_matrix) ? scout.slot_matrix : [];
  const watchlist = Array.isArray(scout.watchlist) ? scout.watchlist : [];
  const scoutRuns = Array.isArray(scout.recent_runs) ? scout.recent_runs : [];
  const knowledgeRadar = scout.knowledge_radar || {};
  const knowledgeItems = Array.isArray(knowledgeRadar.items) ? knowledgeRadar.items : [];
  const pendingApprovals = Array.isArray(kzState.statusData.pending_merge_approvals)
    ? kzState.statusData.pending_merge_approvals
    : [];

  const routing = kzState.statusData.gateway_routing || {};
  const execGw = routing.execution_gateway || 'agy_local';
  const extCritics = routing.has_external_critics ? (routing.critic_gateways || []) : [];
  const majorCriticModel = routing.major_critic_model || '';
  const hasAstraMajor = Boolean(routing.has_astra_major_critic && majorCriticModel);
  const criticFailover = kzState.statusData.critic_failover || {};
  const criticFailoverActive = Boolean(criticFailover.active);
  const codexResetLabel = criticFailover.resets_at
    ? fmtShortTime(criticFailover.resets_at)
    : (criticFailover.cooldown_until ? fmtShortTime(criticFailover.cooldown_until) : '');
  const codexQuotaNote = criticFailover.reason || (criticFailover.primary_used_pct != null
    ? `Codex 5h ${Math.round(Number(criticFailover.primary_used_pct))}%${criticFailover.secondary_used_pct != null ? ` (tuần ${Math.round(Number(criticFailover.secondary_used_pct))}%)` : ''}${codexResetLabel ? ` · hồi ${codexResetLabel}` : ''}`
    : `${criticFailover.primary_gateway || 'codex_local'} hết quota${codexResetLabel ? ` · hồi ${codexResetLabel}` : ''}`);

  const gov = kzState.statusData.governor || {};
  const minRamMb = Number(kzState.statusData.min_free_ram_mb || 4096);
  const availRamMb = gov.ram_available_mb != null ? Number(gov.ram_available_mb) : null;
  const ramOk = gov.ram_pressure_level !== 'critical' && availRamMb != null && availRamMb > minRamMb;
  const maxParallel = Number(kzState.statusData.max_parallel_cycles || dir.max_parallel_cycles || 4);
  const activeParallel = Math.max(Number(kzState.statusData.active_parallel_cycles || 0), liveCycles.length);

  const tokTel = kzState.statusData.token_telemetry || {};
  const tickSummary = dir.last_tick_summary || {};
  const tickResults = Array.isArray(tickSummary.results) ? tickSummary.results : [];
  const lastManual = kzState.statusData.last_manual_dispatch || null;
  const tickNoteParts = [];
  if (tickResults.length) {
    tickNoteParts.push(
      tickResults
        .slice(0, 2)
        .map((r) => `${r.project_slug}: ${r.error ? 'err: ' + r.error : (r.spawned ? `+${r.spawned} (${r.active_parallel || liveCycles.length}/${r.max_parallel || maxParallel})` : (r.deferred ? fmtTickReason(r.reason) : (r.merged ? 'merged' : fmtTickReason(r.reason))))}`)
        .join(' · ')
    );
  } else {
    tickNoteParts.push(dir.enabled ? 'Chờ heartbeat kế tiếp...' : `Paused: ${dir.paused_reason || 'manual'}`);
  }
  if (lastManual && (lastManual.deferred || lastManual.status === 'error')) {
    tickNoteParts.push(fmtTickReason(lastManual.reason));
  }
  const tickNote = tickNoteParts.filter(Boolean).join(' · ');

  const tokCapRaw = Number(dir.daily_token_cap ?? 0);
  const tokUnlimited = Boolean(dir.token_limit_unlimited) || tokCapRaw <= 0;
  const tokCompletedToday = Number(tokTel.tokens_used_today ?? dir.tokens_used_today ?? 0);
  const tokInFlight = Number(tokTel.tokens_in_flight || 0);
  const tokTodayEff = Number(tokTel.effective_tokens_today ?? (tokCompletedToday + tokInFlight));
  const tok24h = Number(tokTel.tokens_last_24h ?? tokTodayEff);
  const tokCachedAll = Number(tokTel.cached_input_tokens_all_time || 0);
  const tokCacheHitPct = Number(tokTel.cache_hit_rate_pct || 0);
  const tokAvgCycle = Number(tokTel.avg_tokens_per_cycle || 0);
  const cycCapRaw = Number(dir.max_cycles_per_day ?? 0);
  const cycUnlimited = Boolean(dir.cycle_limit_unlimited) || cycCapRaw <= 0;

  const missionGoal = String(
    dir.mission_goal
    || 'Ưu tiên 24/7 tối ưu chính SoftwareFactory trước: tổng hợp tín hiệu từ nhiều session chat/planning, human feedback, lỗi thực tế và luồng làm lại website theo link để chuẩn hóa mọi luồng build app web, check lỗi và tự tối ưu.'
  );
  const sigCounts = kzState.statusData.signal_counts || (dir.last_signal_digest && dir.last_signal_digest.summary_counts) || {};
  const autoDeploy = kzState.statusData.auto_deploy || {};
  const deployCoord = kzState.statusData.deploy_coordination || {};
  const pendingDeploy = deployCoord.active ? deployCoord : (autoDeploy.pending || null);
  const deployWaiting = Array.isArray(deployCoord.waiting_on) ? deployCoord.waiting_on : [];
  const deploySyncTarget = String(deployCoord.sync_target || (pendingDeploy && pendingDeploy.sync_target) || 'kaizen');
  const isDrainingMain = Boolean(deployCoord.active && deploySyncTarget === 'main');

  const gitSync = pdata.git_sync || kzState.statusData.git_sync || {};
  const pendingExportedCnt = Math.max(pendingApprovals.length, Number(gitSync.pending_exported_count || 0));
  const conflictExportedCnt = Math.max(
    successfulCycles.filter((c) => c.status === 'exported' && c.approval_status === 'merge_conflict').length,
    Number(gitSync.conflict_exported_count || 0),
  );
  const mainAheadCnt = Number(gitSync.main_ahead_count || 0);
  const hasOrigin = Boolean(gitSync.has_origin);
  const dirtyCnt = Number(gitSync.dirty_count || 0);
  const kaizenBranchLabel = String(gitSync.kaizen_branch || 'kaizen/live');
  const isFactoryAutoMerge = kzState.selectedSlug === 'factory' && pdata.profile?.merge_policy === 'auto_merge_main';
  const isAutoSyncMode = Boolean(gitSync.auto_sync_enabled ?? isFactoryAutoMerge);
  const lastDep = deployCoord.last_deployed || autoDeploy.last_deploy || null;
  const lastAutoPush = gitSync.last_auto_push || autoDeploy.last_auto_push || null;

  // Only show branches that genuinely require user attention (conflict or awaiting merge).
  // Already-merged cycles are accessible directly in the Chu kỳ → Thành công view without duplication.
  const actionableSyncCycles = successfulCycles.filter((c) => {
    if (c.status !== 'exported') return false;
    if (c.approval_status === 'merge_conflict') return true;
    return Boolean(c.exported_branch && !['approved_merged', 'rejected', 'requeued_after_conflict'].includes(c.approval_status));
  });
  const showSyncBox = Boolean(
    successfulCycles.length || pendingExportedCnt > 0 || conflictExportedCnt > 0 || mainAheadCnt > 0 || gitSync.needs_reload || deployCoord.active || lastAutoPush?.error
  );
  const backlogStatus = kzState.statusData.backlog_status || {};

  const renderNow = new Date();
  const queueTotal = Number(kzState.statusData.factory_open_opportunities_count ?? queuedOpps.length);
  const proposalsList = Array.isArray(kzState.proposalsData) && kzState.proposalsData.length
    ? kzState.proposalsData
    : (Array.isArray(kzState.statusData.proposals) ? kzState.statusData.proposals : []);
  const proposalCounts = kzState.statusData.proposals_counts || {};
  const pendingProposalsCount = Number(
    kzState.statusData.pending_proposals_count
    ?? proposalCounts.pending_approval
    ?? proposalsList.filter((p) => p.state === 'pending_approval').length
  );
  const activeProjects = Array.isArray(kzState.statusData.active_projects) ? kzState.statusData.active_projects : [];

  const tabBodyHtml = kzState.activeTab === 'queue'
    ? renderQueueTab({ queuedOpps, liveCycles, backlogStatus, blocked: tickSummary.blocked_opportunities || {}, total: queueTotal })
    : (kzState.activeTab === 'proposals'
      ? renderProposalsTab({ proposals: proposalsList, activeProjects, proposalCounts })
      : (kzState.activeTab === 'system'
        ? renderSystemTab({ missionGoal, sigCounts, dir, snap, slotMatrix, scout, scoutRuns, watchlist, knowledgeRadar, knowledgeItems })
        : renderCyclesTab({ completedCycles, successfulCycles, liveById, renderNow })));

  el.innerHTML = `
    <div class="card kz-card ${dir.enabled ? 'is-active-loop' : ''}">
      <div class="kz-head">
        <div class="kz-head-left">
          <h3 class="kz-title">Autonomous Kaizen</h3>
          ${dir.enabled ? kzPill('● Active 24/7', 'is-ok') : kzPill('Paused', 'is-warn')}
          ${isFactoryAutoMerge
            ? kzPill('Tự động · Auto-sync main', 'is-cyan', 'Tự gộp vào main sau kiểm thử, tự push origin/main và tự reload server khi rảnh & không có file runtime đang sửa.')
            : ''}
          ${kzPill(`${activeParallel}/${maxParallel} luồng`, activeParallel > 0 ? 'is-cyan' : '')}
          ${backlogStatus.phase === 'meta_kaizen' ? kzPill(`P1 · Director (${backlogStatus.phase_remaining})`, 'is-cyan') : ''}
          ${backlogStatus.phase === 'factory' ? kzPill(`${backlogStatus.scheduler_mode === "active" ? "Bug-First" : "Factory"} (${backlogStatus.phase_remaining})`, 'is-accent') : ''}
          ${backlogStatus.backlog_drain_mode ? kzPill(`Chạy lại: ${backlogStatus.deferred_count || 0} hold · ${backlogStatus.failed_count || 0} fail`, 'is-warn') : ''}
          ${baselineFailed ? kzPill('⚠ Baseline Failed', 'is-err', baselineHealth.failure_signature || '') : ''}
          ${criticFailoverActive ? kzPill(`Fallback: ${criticFailover.fallback_model || criticFailover.fallback_gateway}`, 'is-warn', codexQuotaNote) : ''}
        </div>
        <div class="cp-inline-controls">
          <select id="kz-parallel-select" class="input-dark" style="min-width:100px" aria-label="Số luồng tối ưu song song" title="Số vòng tối ưu chạy song song đồng thời">
            ${[1, 2, 3, 4, 5, 6].map((n) => `<option value="${n}" ${n === maxParallel ? 'selected' : ''}>${n} luồng</option>`).join('')}
          </select>
          <button type="button" class="btn btn-xs" id="kz-self-audit-btn" ${kzState.busy ? 'disabled' : ''} title="Chạy Multi-Agent Self-Audit từ sessions, feedback, lỗi &amp; missions">
            Self-Audit
          </button>
          <button type="button" class="btn btn-xs ${dir.enabled ? '' : 'btn-primary'}" id="kz-toggle-director-btn" style="${dir.enabled ? 'border-color:rgba(241,91,88,.45);color:var(--red)' : ''}">
            ${dir.enabled ? 'Pause' : 'Activate 24/7'}
          </button>
        </div>
      </div>

      <!-- Flat 4-Cell Telemetry Strip -->
      <div class="kz-kpi-strip">
        <div class="kz-kpi-cell">
          <div class="kz-kpi-k">
            <span>Tokens hôm nay</span>
            <span class="mono" style="color:var(--green)">${tokUnlimited ? '∞' : fmtTokens(tokCapRaw)}</span>
          </div>
          <div class="kz-kpi-v mono">
            ${fmtTokens(tokTodayEff)}${tokInFlight > 0 ? `<span class="kz-kpi-accent"> +${fmtTokens(tokInFlight)}</span>` : ''}
          </div>
          <div class="kz-kpi-sub mono">24h ${fmtTokens(tok24h)}${tokCachedAll > 0 ? ` · Cache ${tokCacheHitPct.toFixed(0)}%` : ''} · TB ${fmtTokens(tokAvgCycle)}/vòng</div>
        </div>

        <div class="kz-kpi-cell">
          <div class="kz-kpi-k">
            <span>Chu kỳ tổng</span>
            <span class="mono">${dir.cycles_today || 0}/${cycUnlimited ? '∞' : cycCapRaw} hôm nay</span>
          </div>
          <div class="kz-kpi-v mono">
            <span style="color:var(--green)">${countMerged}</span> merged${countVerified > 0 ? `<span class="kz-kpi-accent"> · ${countVerified} verified</span>` : ''}${directResolvedCnt > 0 ? `<span class="kz-kpi-muted"> (+${directResolvedCnt})</span>` : ''}
          </div>
          <div class="kz-kpi-sub mono">Revise ${countNeedsRevision} · Reject ${countTrueRejected} · Infra ${countInfraOrGateway}</div>
        </div>

        <div class="kz-kpi-cell">
          <div class="kz-kpi-k">
            <span>3D Frontier</span>
            <span class="mono">${snap?.git_sha ? esc(snap.git_sha.slice(0, 7)) : '—'}</span>
          </div>
          <div class="kz-kpi-v mono" style="color:var(--accent)">
            ${snap ? Number(snap.composite_score || 100).toFixed(1) : '—'}
          </div>
          <div class="kz-kpi-sub mono">S:${snap ? Number(snap.space_score).toFixed(0) : '—'} · T:${snap ? Number(snap.time_score).toFixed(0) : '—'} · E:${snap ? Number(snap.energy_score).toFixed(0) : '—'}</div>
        </div>

        <div class="kz-kpi-cell ${criticFailoverActive ? 'is-warn' : ''}">
          <div class="kz-kpi-k">
            <span>Routing</span>
            <span class="mono">kaizen auto</span>
          </div>
          <div class="kz-kpi-v mono" style="font-size:12.5px">${esc(execGw)}</div>
          <div class="kz-kpi-sub mono" title="${esc(criticFailoverActive ? `${codexQuotaNote} → ${criticFailover.fallback_model || criticFailover.fallback_gateway}` : (hasAstraMajor ? `Major Critic: ${majorCriticModel}` : extCritics.join(', ')))}">
            ${criticFailoverActive
              ? `Fallback: ${esc(criticFailover.fallback_model || criticFailover.fallback_gateway)}`
              : (hasAstraMajor ? `Critic: ${esc(majorCriticModel)}` : `Critics: ${esc(extCritics.length ? extCritics.join(', ') : 'Auto')}`)}
          </div>
        </div>
      </div>

      ${baselineFailed ? `
        <div class="kz-alert-err">
          <div class="kz-alert-head">
            <strong>⚠ Lỗi kiểm thử nền (BASELINE_FAILED) — Đã tạm dừng các tác vụ khác</strong>
            <span class="mono kz-subbar-hint">${esc(baselineHealth.failure_signature || '')}${baselineHealth.affected_cycles_count ? ` · chặn ${baselineHealth.affected_cycles_count} lượt` : ''}</span>
          </div>
          <div class="mono" style="font-size:11px;margin-top:4px">${esc(baselineHealth.error_summary || 'Kiểm thử nền thất bại trước khi sửa code.')}</div>
          ${baselineHealth.fix_opportunity_id ? `<div class="mono" style="font-size:10.5px;color:var(--cyan);margin-top:3px">Đang gom vào duy nhất 1 tác vụ sửa lỗi nền: ${esc(baselineHealth.fix_opportunity_id)}</div>` : ''}
        </div>
      ` : ''}

      <!-- Compact 1-Line Git Sync Action Bar -->
      ${renderGitSyncBar({
        showSyncBox,
        hasOrigin,
        kaizenBranchLabel,
        mainAheadCnt,
        gitSync,
        isAutoSyncMode,
        pendingExportedCnt,
        conflictExportedCnt,
        isDrainingMain,
        deployCoord,
        deploySyncTarget,
        deployWaiting,
        dirtyCnt,
        lastDep,
        lastAutoPush,
        successfulCycles,
        actionableSyncCycles,
      })}

      <!-- Compact 1-Line Heartbeat (live worker rows live in the unified Đang chạy card) -->
      ${renderKaizenHeartbeatLine({ liveCount: liveCycles.length, maxParallel, dir, tickNote, availRamMb, ramOk })}

      <!-- Unified Full-Width Tabbed Workspace -->
      <div class="kz-workspace">
        <div class="kz-tabs" role="tablist" aria-label="Khu vực dữ liệu Autonomous Kaizen">
          <button
            type="button"
            role="tab"
            class="kz-tab ${kzState.activeTab === 'cycles' ? 'is-active' : ''}"
            data-kz-tab="cycles"
            aria-selected="${kzState.activeTab === 'cycles' ? 'true' : 'false'}"
          >Chu kỳ <span class="kz-tab-count mono">${completedCycles.length}</span></button>
          <button
            type="button"
            role="tab"
            class="kz-tab ${kzState.activeTab === 'queue' ? 'is-active' : ''}"
            data-kz-tab="queue"
            aria-selected="${kzState.activeTab === 'queue' ? 'true' : 'false'}"
          >Hàng đợi <span class="kz-tab-count mono">${queueTotal}</span></button>
          <button
            type="button"
            role="tab"
            class="kz-tab ${kzState.activeTab === 'proposals' ? 'is-active' : ''}"
            data-kz-tab="proposals"
            aria-selected="${kzState.activeTab === 'proposals' ? 'true' : 'false'}"
          >Đề xuất duyệt <span class="kz-tab-count mono">${pendingProposalsCount}</span></button>
          <button
            type="button"
            role="tab"
            class="kz-tab ${kzState.activeTab === 'system' ? 'is-active' : ''}"
            data-kz-tab="system"
            aria-selected="${kzState.activeTab === 'system' ? 'true' : 'false'}"
          >Hệ thống</button>
        </div>
        <div class="kz-tab-panel" role="tabpanel">
          ${tabBodyHtml}
        </div>
      </div>
    </div>
  `;

  el.querySelectorAll('[data-kz-scroll]').forEach((node) => {
    const key = node.getAttribute('data-kz-scroll');
    if (scrollMap.has(key)) node.scrollTop = scrollMap.get(key) || 0;
  });

  // Tab switching (click + Left/Right arrow keyboard navigation)
  const tabBtns = Array.from(el.querySelectorAll('[data-kz-tab]'));
  tabBtns.forEach((tabBtn, idx) => {
    tabBtn.addEventListener('click', () => {
      const nextTab = tabBtn.getAttribute('data-kz-tab') || 'cycles';
      if (kzState.activeTab === nextTab) return;
      kzState.activeTab = nextTab;
      renderKaizenPanel();
    });
    tabBtn.addEventListener('keydown', (ev) => {
      if (ev.key !== 'ArrowRight' && ev.key !== 'ArrowLeft') return;
      ev.preventDefault();
      const nextIdx = (idx + (ev.key === 'ArrowRight' ? 1 : -1) + tabBtns.length) % tabBtns.length;
      const targetTab = tabBtns[nextIdx]?.getAttribute('data-kz-tab');
      if (targetTab) {
        kzState.activeTab = targetTab;
        renderKaizenPanel();
        el.querySelector(`[data-kz-tab="${targetTab}"]`)?.focus();
      }
    });
  });

  // Jump from Git Sync bar straight to Chu kỳ → Thành công
  el.querySelector('#kz-jump-merged-btn')?.addEventListener('click', () => {
    kzState.activeTab = 'cycles';
    kzState.cycleFilter = 'success';
    renderKaizenPanel();
  });

  // Jump from heartbeat line to unified Đang chạy card
  el.querySelector('#kz-jump-live-btn')?.addEventListener('click', () => {
    document.getElementById('cp-active-runs-card')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  });

  // Cycle status filter chips
  el.querySelectorAll('.kz-filter-chip[data-filter]').forEach((btn) => {
    btn.addEventListener('click', () => {
      kzState.cycleFilter = btn.getAttribute('data-filter') || 'all';
      renderKaizenPanel();
    });
  });

  // Proposal state & project filters
  el.querySelectorAll('.kz-prop-state-chip').forEach((btn) => {
    btn.addEventListener('click', () => {
      kzState.proposalStateFilter = btn.getAttribute('data-prop-state') || 'pending_approval';
      renderKaizenPanel();
    });
  });

  el.querySelector('#kz-prop-project-filter')?.addEventListener('change', (ev) => {
    kzState.proposalProjectFilter = String(ev.target.value || 'all');
    renderKaizenPanel();
  });

  el.querySelector('#kz-scan-projects-btn')?.addEventListener('click', async () => {
    kzState.busy = true;
    renderKaizenPanel();
    try {
      const targetProj = kzState.proposalProjectFilter && kzState.proposalProjectFilter !== 'all'
        ? kzState.proposalProjectFilter
        : '';
      const { data } = await kzApi('/api/kaizen/scan-projects', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ project: targetProj, include_factory: true }),
      });
      if (typeof window.toast === 'function') {
        window.toast(
          data?.ok
            ? `🔍 Quét xong ${data.projects_scanned || 0} dự án · +${data.proposals_saved || 0} đề xuất chờ duyệt (0 token)`
            : `❌ ${data?.error || 'Quét đề xuất thất bại'}`
        );
      }
    } finally {
      kzState.busy = false;
      await refreshKaizen();
    }
  });

  el.querySelectorAll('.kz-approve-proposal-btn').forEach((btn) => {
    btn.addEventListener('click', async (ev) => {
      ev.stopPropagation();
      const pid = btn.getAttribute('data-proposal-id') || '';
      const ver = Number(btn.getAttribute('data-proposal-version') || 0);
      if (!pid || kzState.busy) return;
      kzState.busy = true;
      renderKaizenPanel();
      try {
        const { data } = await kzApi(`/api/kaizen/proposals/${encodeURIComponent(pid)}/approve`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ expected_version: ver || undefined }),
        });
        if (typeof window.toast === 'function') {
          window.toast(
            data?.ok
              ? '✅ Đã duyệt đề xuất và đưa vào hàng đợi thực thi (sẽ tạo nhánh kiểm thử trước khi gộp).'
              : `⚠️ ${data?.error || 'Không thể duyệt đề xuất'}`
          );
        }
        if (typeof kzState.onMutated === 'function') kzState.onMutated();
      } finally {
        kzState.busy = false;
        await refreshKaizen();
      }
    });
  });

  el.querySelectorAll('.kz-reject-proposal-btn').forEach((btn) => {
    btn.addEventListener('click', async (ev) => {
      ev.stopPropagation();
      const pid = btn.getAttribute('data-proposal-id') || '';
      const ver = Number(btn.getAttribute('data-proposal-version') || 0);
      if (!pid || kzState.busy) return;
      const reason = typeof window.prompt === 'function'
        ? (window.prompt('Lý do từ chối đề xuất này (tạm ẩn 14 ngày):', 'Chưa cần tính năng này') || '').trim()
        : 'Từ chối từ Control Plane UI';
      if (!reason) return;
      kzState.busy = true;
      renderKaizenPanel();
      try {
        const { data } = await kzApi(`/api/kaizen/proposals/${encodeURIComponent(pid)}/reject`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ expected_version: ver || undefined, reason }),
        });
        if (typeof window.toast === 'function') {
          window.toast(
            data?.ok
              ? '✕ Đã từ chối đề xuất (ẩn trong 14 ngày trừ khi mã nguồn thay đổi).'
              : `⚠️ ${data?.error || 'Không thể từ chối đề xuất'}`
          );
        }
        if (typeof kzState.onMutated === 'function') kzState.onMutated();
      } finally {
        kzState.busy = false;
        await refreshKaizen();
      }
    });
  });

  el.querySelectorAll('.kz-reopen-proposal-btn').forEach((btn) => {
    btn.addEventListener('click', async (ev) => {
      ev.stopPropagation();
      const pid = btn.getAttribute('data-proposal-id') || '';
      if (!pid || kzState.busy) return;
      kzState.busy = true;
      renderKaizenPanel();
      try {
        const { data } = await kzApi(`/api/kaizen/proposals/${encodeURIComponent(pid)}/reopen`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ reason: 'Mở lại từ Control Plane UI' }),
        });
        if (typeof window.toast === 'function') {
          window.toast(data?.ok ? '↺ Đã mở lại đề xuất về trạng thái Chờ duyệt.' : `⚠️ ${data?.error || 'Không thể mở lại đề xuất'}`);
        }
      } finally {
        kzState.busy = false;
        await refreshKaizen();
      }
    });
  });

  el.querySelectorAll('.kz-view-cycle-btn').forEach((btn) => {
    btn.addEventListener('click', (ev) => {
      ev.stopPropagation();
      const cid = btn.getAttribute('data-cycle-id') || '';
      openKaizenCycleDetail(cid, liveById.get(cid) || null, btn);
    });
  });

  el.querySelectorAll('.kz-row-clickable[data-row-cycle-id]').forEach((row) => {
    row.addEventListener('click', (ev) => {
      if (ev.target.closest('button, a, input, select')) return;
      const cid = row.getAttribute('data-row-cycle-id') || '';
      const btn = row.querySelector('.kz-view-cycle-btn');
      openKaizenCycleDetail(cid, liveById.get(cid) || null, btn);
    });
  });

  el.querySelector('#kz-parallel-select')?.addEventListener('change', async (ev) => {
    const nextPar = Math.max(1, Math.min(6, Number(ev.target.value || 4)));
    const { data } = await kzApi('/api/kaizen/director', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ max_parallel_cycles: nextPar }),
    });
    if (typeof window.toast === 'function') {
      window.toast(data?.ok ? `⚡ Đã đặt chạy song song tối đa ${nextPar} luồng Kaizen` : `❌ ${data?.error || 'Update failed'}`);
    }
    await refreshKaizen();
  });

  el.querySelector('#kz-self-audit-btn')?.addEventListener('click', async () => {
    kzState.busy = true;
    renderKaizenPanel();
    try {
      const { data } = await kzApi('/api/kaizen/self-audit', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ force: true, lookback_days: 14 }),
      });
      if (typeof window.toast === 'function') {
        window.toast(
          data?.skipped
            ? (data.reason === 'audit_in_progress' ? 'Factory đang tự kiểm tra.' : 'Đã bỏ qua lượt tự kiểm tra này.')
            : data?.ok
            ? `🧠 Factory Self-Audit xong: +${data.opportunities_upserted || 0} đề xuất tối ưu mới (từ sessions, feedback, lỗi & website missions)`
            : `❌ ${data?.error || 'Self-audit failed'}`
        );
      }
    } finally {
      kzState.busy = false;
      await refreshKaizen();
    }
  });

  el.querySelector('#kz-toggle-director-btn')?.addEventListener('click', async () => {
    const nextEnabled = !Boolean(dir.enabled);
    const { data } = await kzApi('/api/kaizen/director', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        enabled: nextEnabled,
        paused_reason: nextEnabled ? '' : 'Paused from Control Plane UI',
      }),
    });
    if (typeof window.toast === 'function') {
      window.toast(data?.ok ? (nextEnabled ? '♾️ Zero-Human Kaizen Loop ACTIVATED' : '⏸ Kaizen Loop paused') : `❌ ${data?.error}`);
    }
    await refreshKaizen();
  });

  el.querySelector('#kz-sync-merge-main-btn')?.addEventListener('click', async () => {
    kzState.busy = true;
    renderKaizenPanel();
    try {
      const { data } = await kzApi('/api/kaizen/sync-merge-deploy', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          project_slug: kzState.selectedSlug || 'factory',
          sync_target: 'main',
          approved_by: 'dashboard_ui',
        }),
      });
      if (typeof window.toast === 'function') {
        if (data?.queued) {
          const waiting = Array.isArray(data.waiting_on) && data.waiting_on.length
            ? ` (chờ ${data.waiting_on.join(', ')})`
            : '';
          window.toast(`🚦 Đã mở lượt nghỉ đồng bộ → main${waiting} — chốt xong sẽ tự Merge tổng, Deploy & Push!`);
        } else if (data?.ok) {
          const bm = data.batch_merge || {};
          const gp = data.git_push || {};
          const mergedCnt = Number(bm.merged_count || 0);
          const parts = [
            mergedCnt > 0 ? `${mergedCnt} nhánh gộp` : '',
            gp.main_pushed ? 'đã push origin/main' : (gp.kaizen_pushed ? `đã push ${gp.kaizen_remote || 'origin/kaizen/live'}` : ''),
          ].filter(Boolean);
          window.toast(`✅ Đã đồng bộ main${parts.length ? ` (${parts.join(', ')})` : ''} — đang reload!`);
        } else {
          window.toast(`⚠️ ${data?.error || 'Không thể đồng bộ Merge tổng'}`);
        }
      }
      if (typeof kzState.onMutated === 'function') kzState.onMutated();
    } finally {
      kzState.busy = false;
      await refreshKaizen();
    }
  });

  el.querySelectorAll('.kz-requeue-conflict-btn').forEach((btn) => {
    btn.addEventListener('click', async (ev) => {
      ev.stopPropagation();
      const cid = btn.getAttribute('data-cycle-id') || '';
      if (!cid || kzState.busy) return;
      kzState.busy = true;
      renderKaizenPanel();
      try {
        const { data } = await kzApi(`/api/kaizen/cycles/${encodeURIComponent(cid)}/requeue`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ requested_by: 'dashboard_ui' }),
        });
        if (typeof window.toast === 'function') {
          window.toast(
            data?.ok
              ? '🔁 Đã xóa nhánh cũ bị conflict và mở lại tác vụ chạy sạch trên HEAD mới!'
              : `⚠️ ${data?.error || 'Không thể mở lại tác vụ'}`
          );
        }
        if (typeof kzState.onMutated === 'function') kzState.onMutated();
      } finally {
        kzState.busy = false;
        await refreshKaizen();
      }
    });
  });

  el.querySelectorAll('.kz-reject-conflict-btn').forEach((btn) => {
    btn.addEventListener('click', async (ev) => {
      ev.stopPropagation();
      const cid = btn.getAttribute('data-cycle-id') || '';
      if (!cid || kzState.busy) return;
      kzState.busy = true;
      renderKaizenPanel();
      try {
        const { data } = await kzApi(`/api/kaizen/cycles/${encodeURIComponent(cid)}/reject`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ rejected_by: 'dashboard_ui', reason: 'Dismissed conflicted branch from Control Plane UI' }),
        });
        if (typeof window.toast === 'function') {
          window.toast(
            data?.ok
              ? '🗑 Đã bỏ qua nhánh bị conflict và dọn nhánh tạm.'
              : `⚠️ ${data?.error || 'Không thể bỏ qua nhánh'}`
          );
        }
        if (typeof kzState.onMutated === 'function') kzState.onMutated();
      } finally {
        kzState.busy = false;
        await refreshKaizen();
      }
    });
  });

  el.querySelectorAll('[data-kz-open-resources]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const tab = btn.getAttribute('data-kz-open-resources') || 'discovery';
      if (typeof window.navigateTo === 'function') {
        window.navigateTo('resources', { tab });
      }
    });
  });

}

export function stopKaizenPolling() {
  clearInterval(kzState.pollTimer);
  kzState.pollTimer = null;
  kzState.refresh?.abort();
  kzState.detail?.abort();
  kzState.rootEl = null;
}

export async function mountKaizenControl(containerEl, opts = {}) {
  stopKaizenPolling();
  kzState.rootEl = containerEl;
  kzState.projects = Array.isArray(opts.projects) ? opts.projects : [];
  kzState.onMutated = opts.onMutated || null;
  kzState.pollTimer = setInterval(() => {
    if (!containerEl.isConnected) return stopKaizenPolling();
    if (document.hidden || kzState.busy || kzState.refresh || kzState.detail) return;
    if (containerEl.querySelector('input:focus, select:focus')) return;
    refreshKaizen();
  }, 12000);
  await refreshKaizen();
}
