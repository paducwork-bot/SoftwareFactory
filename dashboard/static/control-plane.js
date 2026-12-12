// SoftwareFactory Control Plane — Phases 1–4 Workbench ES Module (v4.0.1)
// Mounts into Feature Workbench (#cp-workbench-slot) using zero build tooling:
//   - Verified Adapter selector (GET /api/adapters/capabilities)
//   - 1-Click Read-Only Agent Review (POST /api/features/<proj>/<feat>/runs)
//   - Live Composite-Cursor SSE Stream + Graceful Cancel
//   - Feature-Level Execution History + Execution Replay Modal + Worktree Diff/Approval Gate
//   - Persistent Feature Mini-Chat + 3 North-Star KPIs + Proactive Findings

import { openDiffApprovalModal, renderFindingsPanel } from './diff-approval.js?v=3';
import { mountFeatureMiniChat, renderKPISummary } from './project-chat.js?v=2';

const CSRF_HEADER = { 'X-SF-Requested-With': 'SoftwareFactory' };

let activeEventSource = null;
let activeRunId = '';
let cachedAdapters = null;
let featurePanelGen = 0;
let featureHistoryGen = 0;

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

async function cpFetch(url, opts = {}) {
  const headers = { ...CSRF_HEADER, ...(opts.headers || {}) };
  const res = await fetch(url, { ...opts, headers, credentials: 'same-origin' });
  if (res.status === 401) {
    window.location.href = '/login';
    throw new Error('Unauthorized');
  }
  const data = await res.json().catch(() => ({ ok: false, error: `HTTP ${res.status}` }));
  return { status: res.status, data };
}

function statusPill(label, kind) {
  const colors = {
    succeeded: 'var(--green)',
    passed: 'var(--green)',
    done: 'var(--green)',
    running: 'var(--accent)',
    starting: 'var(--accent)',
    claimed: 'var(--accent)',
    queued: 'var(--yellow)',
    failed: 'var(--red)',
    blocked: 'var(--red)',
    cancelled: 'var(--muted)',
    timed_out: 'var(--red)',
    interrupted: 'var(--yellow)',
  };
  const c = colors[kind] || 'var(--muted)';
  return `<span style="display:inline-block;padding:1px 7px;border-radius:10px;font-size:11px;border:1px solid ${c};color:${c};font-family:'SF Mono',ui-monospace,monospace">${esc(label)}</span>`;
}

async function loadVerifiedAdapters(force = false) {
  if (cachedAdapters && !force) return cachedAdapters;
  try {
    const { data } = await cpFetch('/api/adapters/capabilities');
    if (data && data.ok) {
      cachedAdapters = data.adapters || [];
      return cachedAdapters;
    }
  } catch (_) {}
  return [];
}

function closeActiveStream() {
  if (activeEventSource) {
    try { activeEventSource.close(); } catch (_) {}
    activeEventSource = null;
  }
}

function ensureReplayModal() {
  let modal = document.getElementById('cp-replay-modal');
  if (modal) return modal;
  modal = document.createElement('div');
  modal.id = 'cp-replay-modal';
  modal.className = 'modal-overlay';
  modal.innerHTML = `
    <div class="modal" style="width:760px;max-width:94vw;max-height:86vh;display:flex;flex-direction:column">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">
        <h3 style="margin:0">🔎 Execution Replay: <span id="cp-replay-title" class="mono" style="color:var(--accent)"></span></h3>
        <button class="btn btn-xs" id="cp-replay-close">✕</button>
      </div>
      <div id="cp-replay-body" style="overflow:auto;font-size:12px;line-height:1.5"></div>
    </div>
  `;
  modal.addEventListener('click', (e) => {
    if (e.target === modal) modal.classList.remove('show');
  });
  modal.querySelector('#cp-replay-close').addEventListener('click', () => modal.classList.remove('show'));
  document.body.appendChild(modal);
  return modal;
}

async function openReplayModal(runId) {
  const modal = ensureReplayModal();
  const titleEl = modal.querySelector('#cp-replay-title');
  const bodyEl = modal.querySelector('#cp-replay-body');
  titleEl.textContent = runId;
  bodyEl.innerHTML = '<div class="loading">Loading Execution Replay...</div>';
  modal.classList.add('show');

  const { data } = await cpFetch(`/api/runs/${encodeURIComponent(runId)}`);
  if (!data || !data.ok) {
    bodyEl.innerHTML = `<div style="color:var(--red)">❌ ${esc(data?.error || 'Not found')}</div>`;
    return;
  }
  const r = data.run || {};
  const wi = data.work_item || {};
  const rp = data.replay || {};
  const verifs = data.verifications || [];
  const events = data.events || [];
  const v0 = verifs[0] || {};

  bodyEl.innerHTML = `
    <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:10px">
      ${statusPill('exec:' + r.execution_status, r.execution_status)}
      ${statusPill('verif:' + r.verification_status, r.verification_status)}
      ${statusPill('wi:' + (wi.status || '—'), wi.status)}
      <span class="mono" style="color:var(--muted)">adapter: ${esc(r.adapter_id)} · model: ${esc(r.model || '(default)')}</span>
      <span class="mono" style="color:var(--muted)">tokens: ${esc(r.total_tokens ?? '—')} · ${r.duration_ms != null ? (r.duration_ms / 1000).toFixed(1) + 's' : '—'}</span>
      ${r.worktree_path ? `<button class="btn btn-xs btn-primary" id="cp-replay-open-diff" style="margin-left:auto">🔀 Diff &amp; Approval</button>` : ''}
    </div>
    <div style="background:var(--bg);border:1px solid var(--border);border-radius:8px;padding:10px;margin-bottom:10px">
      <div style="font-weight:600;margin-bottom:4px;color:var(--muted)">Reproducibility Provenance</div>
      <div class="mono" style="font-size:11px;color:var(--text);word-break:break-all">
        base_commit: ${esc(r.base_git_commit || '—')}<br>
        standards_hash: ${esc((rp.standards_hash || '').slice(0, 16) || '—')} · compiler: ${esc(rp.context_compiler_version || '—')}<br>
        project_os_digest: ${esc((rp.project_os_digest || '').slice(0, 16) || '—')} · prompt_sha256: ${esc((rp.prompt_sha256 || '').slice(0, 16) || '—')}<br>
        policy_snapshot: ${esc(rp.policy_snapshot_json || '{}')}
      </div>
    </div>
    ${v0.id ? `
      <div style="background:var(--bg);border:1px solid var(--border);border-radius:8px;padding:10px;margin-bottom:10px">
        <div style="font-weight:600;margin-bottom:4px">Verification Result · Score: ${v0.score != null ? esc(v0.score) + '/100' : '—'}</div>
        <div style="font-size:11px;margin-bottom:4px">
          H1: ${v0.h1_deterministic == null ? 'N/A (Phase 1 null)' : v0.h1_deterministic ? 'PASS' : 'FAIL'} ·
          H2: ${v0.h2_security == null ? '—' : v0.h2_security ? 'PASS' : 'FAIL'} ·
          H3: ${v0.h3_source_integrity == null ? '—' : v0.h3_source_integrity ? 'PASS' : 'FAIL'}
        </div>
        <div style="color:var(--muted)">${esc(v0.summary || '')}</div>
      </div>
    ` : ''}
    <details style="margin-bottom:10px">
      <summary style="cursor:pointer;font-weight:600">📜 Rendered Prompt (Redacted)</summary>
      <pre style="white-space:pre-wrap;background:var(--bg);border:1px solid var(--border);border-radius:6px;padding:8px;margin-top:6px;max-height:220px;overflow:auto;font-size:11px">${esc(rp.rendered_prompt_redacted || '(expired or empty)')}</pre>
    </details>
    <details open>
      <summary style="cursor:pointer;font-weight:600">🧭 Audit / Lifecycle Events (${events.length})</summary>
      <div style="margin-top:6px;display:flex;flex-direction:column;gap:4px">
        ${events.map((e) => `
          <div class="mono" style="font-size:11px;background:var(--bg);padding:5px 8px;border-radius:6px;border:1px solid var(--border)">
            <span style="color:var(--muted)">#${e.seq} ${esc((e.created_at || '').slice(11, 19))}</span>
            <strong style="color:var(--accent)"> [${esc(e.event_type)}]</strong>
            <span> ${esc(e.payload_json || '')}</span>
          </div>
        `).join('')}
      </div>
    </details>
  `;
  bodyEl.querySelector('#cp-replay-open-diff')?.addEventListener('click', () => {
    modal.classList.remove('show');
    openDiffApprovalModal(runId);
  });
}

function connectRunStream(runId, projectSlug, featureId) {
  closeActiveStream();
  activeRunId = runId;

  const box = document.getElementById('cp-live-box');
  const logEl = document.getElementById('cp-live-log');
  const statusEl = document.getElementById('cp-live-status');
  const cursorEl = document.getElementById('cp-live-cursor');
  const cancelBtn = document.getElementById('cp-live-cancel');
  if (!box || !logEl) return;

  box.style.display = '';
  logEl.textContent = '';
  if (statusEl) statusEl.innerHTML = statusPill('connecting', 'starting');
  if (cancelBtn) {
    cancelBtn.disabled = false;
    cancelBtn.onclick = async () => {
      cancelBtn.disabled = true;
      await cpFetch(`/api/runs/${encodeURIComponent(runId)}/cancel`, { method: 'POST', body: '{}' });
      if (typeof window.toast === 'function') window.toast('⏹ Sent SIGTERM cancel to Supervisor');
    };
  }

  const es = new EventSource(`/api/runs/${encodeURIComponent(runId)}/stream`, { withCredentials: true });
  activeEventSource = es;

  let pendingLogChunks = [];
  let logTotalLen = logEl.textContent.length;
  let logFlushRaf = 0;

  const flushLogChunks = () => {
    logFlushRaf = 0;
    if (!pendingLogChunks.length) return;
    const batch = pendingLogChunks.join('');
    pendingLogChunks = [];
    logTotalLen += batch.length;
    if (logTotalLen > 60000) {
      const nextText = (logEl.textContent + batch).slice(-50000);
      logEl.textContent = nextText;
      logTotalLen = nextText.length;
    } else {
      logEl.appendChild(document.createTextNode(batch));
    }
    logEl.scrollTop = logEl.scrollHeight;
  };

  const appendLine = (prefix, txt) => {
    pendingLogChunks.push(prefix + txt);
    if (!logFlushRaf) {
      logFlushRaf = requestAnimationFrame(flushLogChunks);
    }
  };

  const onAny = (evName, ev) => {
    if (cursorEl && ev.lastEventId) cursorEl.textContent = ev.lastEventId;
    let data = {};
    if (ev && typeof ev.data === 'string' && ev.data) {
      try { data = JSON.parse(ev.data); } catch (_) {}
    }
    if (evName === 'log') {
      const tag = data.stream === 'stderr' ? '[err] ' : '';
      appendLine(tag, data.text || '');
    } else if (evName === 'lifecycle') {
      const to = data.payload?.to || data.payload?.status || data.payload?.action || '';
      if (statusEl && to) statusEl.innerHTML = statusPill(to, to);
      appendLine('', `\n── [lifecycle] ${JSON.stringify(data.payload || {})}\n`);
    } else if (evName === 'verification') {
      appendLine('', `\n── [verification] score=${data.payload?.score ?? '—'} h3=${data.payload?.h3}\n`);
    } else if (evName === 'metric') {
      const payload = data.payload ?? data;
      appendLine('', `\n── [metric] ${typeof payload === 'string' ? payload : JSON.stringify(payload)}\n`);
    } else if (evName === 'warning') {
      const msg = data.message || data.payload?.message || JSON.stringify(data.payload || data);
      appendLine('[warn] ', `${msg}\n`);
    } else if (evName === 'error') {
      const msg = data.error || data.message || data.payload?.error || data.payload?.message || JSON.stringify(data.payload || data);
      appendLine('[error] ', `${msg}\n`);
    } else if (evName === 'run.finished') {
      if (statusEl) statusEl.innerHTML = statusPill(data.execution_status || 'done', data.execution_status);
      if (cancelBtn) cancelBtn.disabled = true;
      closeActiveStream();
      if (typeof window.toast === 'function') {
        window.toast(`✅ Review finished (${data.execution_status} · verif=${data.verification_status})`);
      }
      if (typeof window.loadProjectFeatures === 'function') {
        window.loadProjectFeatures(projectSlug, featureId);
      }
    }
  };

  for (const evName of ['log', 'lifecycle', 'verification', 'metric', 'warning', 'error', 'run.finished']) {
    es.addEventListener(evName, (ev) => {
      if (activeEventSource !== es || !box.isConnected) {
        if (!box.isConnected) closeActiveStream();
        return;
      }
      // Native EventSource disconnect fires a generic 'error' Event with no ev.data; let es.onerror handle it
      if (evName === 'error' && (typeof ev.data !== 'string' || !ev.data)) {
        return;
      }
      onAny(evName, ev);
    });
  }
  es.onerror = () => {
    if (activeEventSource !== es) return;
    if (!box.isConnected) {
      closeActiveStream();
      return;
    }
    if (es.readyState === EventSource.CLOSED) {
      if (statusEl) statusEl.innerHTML = statusPill('disconnected', 'interrupted');
      closeActiveStream();
    } else if (statusEl) {
      statusEl.innerHTML = statusPill('reconnecting...', 'queued');
    }
  };
}

async function refreshFeatureHistory(projectSlug, featureId) {
  const histEl = document.getElementById('cp-feature-history');
  if (!histEl) return;
  const gen = ++featureHistoryGen;
  try {
    const { data } = await cpFetch(
      `/api/features/${encodeURIComponent(projectSlug)}/${encodeURIComponent(featureId)}/runs?limit=10`
    );
    if (gen !== featureHistoryGen || !histEl.isConnected) return;
    if (!data || !data.ok) {
      histEl.innerHTML = `<div style="font-size:11px;color:var(--muted)">${esc(data?.error || 'Control plane unavailable')}</div>`;
      return;
    }
    const runs = data.runs || [];
    if (!runs.length) {
      histEl.innerHTML = '<div style="font-size:11px;color:var(--muted)">Chưa có Phase 1 Agent Review run nào cho feature này.</div>';
      return;
    }
    histEl.innerHTML = runs.map((r) => `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;padding:6px 8px;border:1px solid var(--border);border-radius:6px;background:var(--bg);margin-bottom:5px;font-size:11px">
        <div style="min-width:0;flex:1">
          <div style="display:flex;gap:5px;align-items:center;flex-wrap:wrap">
            ${statusPill(r.execution_status, r.execution_status)}
            ${statusPill('v:' + r.verification_status, r.verification_status)}
            <span class="mono">${esc(r.adapter_id)}</span>
            ${r.verification_score != null ? `<strong>${esc(r.verification_score)}/100</strong>` : ''}
          </div>
          <div class="mono" style="color:var(--muted);margin-top:2px;font-size:10px">
            ${esc((r.created_at || '').slice(0, 19).replace('T', ' '))}
            ${r.total_tokens != null ? ' · ' + r.total_tokens + ' tok' : ''}
            ${r.duration_ms != null ? ' · ' + (r.duration_ms / 1000).toFixed(1) + 's' : ''}
          </div>
        </div>
        <div style="display:flex;gap:4px">
          ${r.worktree_path ? `<button class="btn btn-xs" data-diff-run="${esc(r.id)}">🔀 Diff</button>` : ''}
          <button class="btn btn-xs" data-replay-run="${esc(r.id)}">🔎 Replay</button>
        </div>
      </div>
    `).join('');
    histEl.querySelectorAll('[data-replay-run]').forEach((btn) => {
      btn.addEventListener('click', () => openReplayModal(btn.dataset.replayRun));
    });
    histEl.querySelectorAll('[data-diff-run]').forEach((btn) => {
      btn.addEventListener('click', () => openDiffApprovalModal(btn.dataset.diffRun, () => refreshFeatureHistory(projectSlug, featureId)));
    });
  } catch (err) {
    if (gen !== featureHistoryGen || !histEl.isConnected) return;
    histEl.innerHTML = `<div style="font-size:11px;color:var(--muted)">${esc(err.message)}</div>`;
  }
}

async function mountFeaturePanel(projectSlug, featureId) {
  const slot = document.getElementById('cp-workbench-slot');
  if (!slot || !projectSlug || !featureId) return;
  const gen = ++featurePanelGen;

  const adapters = await loadVerifiedAdapters();
  if (gen !== featurePanelGen || !slot.isConnected || document.getElementById('cp-workbench-slot') !== slot) return;
  const verified = adapters.filter((a) => Number(a.production_enabled) === 1);
  const optionsHtml = verified.length
    ? verified.map((a) => `<option value="${esc(a.adapter_id)}">${esc(a.adapter_id)} (${esc(a.cli_version || 'verified')})</option>`).join('')
    : '<option value="">No verified adapter (run Harness first)</option>';

  slot.innerHTML = `
    <div style="border-top:1px solid var(--border);padding-top:10px;margin-top:8px">
      <div style="font-size:11px;font-weight:600;color:var(--muted);text-transform:uppercase;margin-bottom:6px">
        ⚡ Control Plane · Read-Only Review (H1=null · Seatbelt)
      </div>
      <div style="display:flex;gap:6px;align-items:stretch;margin-bottom:6px">
        <select id="cp-adapter-select" class="input-dark" style="flex:1;height:28px;font-size:11px;padding:0 6px">${optionsHtml}</select>
        <button id="cp-run-review-btn" class="btn btn-xs btn-primary" style="height:28px" ${verified.length ? '' : 'disabled'}>▶ Run Review</button>
      </div>
      <div id="cp-live-box" style="display:none;background:var(--bg);border:1px solid var(--border);border-radius:6px;padding:8px;margin-bottom:8px">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;margin-bottom:6px">
          <div style="display:flex;align-items:center;gap:6px">
            <span id="cp-live-status"></span>
            <span id="cp-live-cursor" class="mono" style="font-size:10px;color:var(--muted)"></span>
          </div>
          <button id="cp-live-cancel" class="btn btn-xs" style="border-color:var(--red);color:var(--red)">⏹ Cancel</button>
        </div>
        <pre id="cp-live-log" style="margin:0;max-height:180px;overflow:auto;font-size:10.5px;white-space:pre-wrap;color:var(--text)"></pre>
      </div>
      <details open style="margin-top:6px">
        <summary style="cursor:pointer;font-size:11px;font-weight:600;color:var(--muted);text-transform:uppercase;margin-bottom:6px">
          🕒 Feature Execution History
        </summary>
        <div id="cp-feature-history"><div style="font-size:11px;color:var(--muted)">Loading...</div></div>
      </details>
      <details style="margin-top:6px">
        <summary style="cursor:pointer;font-size:11px;font-weight:600;color:var(--muted);text-transform:uppercase;margin-bottom:6px">
          📊 North-Star KPIs &amp; Proactive Findings
        </summary>
        <div id="cp-kpi-box" style="margin-bottom:6px"></div>
        <div id="cp-findings-box"></div>
      </details>
      <div id="cp-mini-chat-slot"></div>
    </div>
  `;

  const runBtn = document.getElementById('cp-run-review-btn');
  if (runBtn) {
    runBtn.addEventListener('click', async () => {
      const adapterId = document.getElementById('cp-adapter-select')?.value || '';
      runBtn.disabled = true;
      try {
        const { status, data } = await cpFetch(
          `/api/features/${encodeURIComponent(projectSlug)}/${encodeURIComponent(featureId)}/runs`,
          {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ adapter_id: adapterId, origin_surface: 'feature' }),
          }
        );
        if (status === 202 && data.ok && data.run_id) {
          if (typeof window.toast === 'function') window.toast(`▶ Started Read-Only Review (${data.run_id})`);
          connectRunStream(data.run_id, projectSlug, featureId);
          refreshFeatureHistory(projectSlug, featureId);
        } else if (typeof window.toast === 'function') {
          window.toast(`❌ ${data?.error || 'Failed to start review'}`, 'var(--red)');
        }
      } catch (err) {
        if (typeof window.toast === 'function') window.toast(`❌ ${err.message}`, 'var(--red)');
      } finally {
        runBtn.disabled = false;
      }
    });
  }

  refreshFeatureHistory(projectSlug, featureId);
  renderKPISummary(document.getElementById('cp-kpi-box'), projectSlug);
  renderFindingsPanel(document.getElementById('cp-findings-box'), projectSlug);
  mountFeatureMiniChat(document.getElementById('cp-mini-chat-slot'), projectSlug, featureId, adapters);
}

window.sfControlPlane = {
  mountFeaturePanel,
  openReplayModal,
  openDiffApprovalModal,
  loadVerifiedAdapters,
  closeActiveStream,
};
