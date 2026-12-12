// SoftwareFactory Control Plane — Phase 2 Diff Viewer, Approval Gate & Findings ES Module (v4.0.1)
// Zero build tooling; mounts into Feature Workbench & Replay modal.

const CSRF_HEADER = { 'X-SF-Requested-With': 'SoftwareFactory' };

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

async function apiJson(url, opts = {}) {
  const headers = { ...CSRF_HEADER, ...(opts.headers || {}) };
  const res = await fetch(url, { ...opts, headers, credentials: 'same-origin' });
  if (res.status === 401) {
    window.location.href = '/login';
    throw new Error('Unauthorized');
  }
  const data = await res.json().catch(() => ({ ok: false, error: `HTTP ${res.status}` }));
  return { status: res.status, data };
}

function ensureDiffModal() {
  let modal = document.getElementById('cp-diff-modal');
  if (modal) return modal;
  modal = document.createElement('div');
  modal.id = 'cp-diff-modal';
  modal.className = 'modal-overlay';
  modal.innerHTML = `
    <div class="modal" style="width:860px;max-width:95vw;max-height:88vh;display:flex;flex-direction:column">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">
        <h3 style="margin:0">🔀 Worktree Diff &amp; Approval Gate: <span id="cp-diff-title" class="mono" style="color:var(--accent)"></span></h3>
        <button class="btn btn-xs" id="cp-diff-close">✕</button>
      </div>
      <div id="cp-diff-body" style="overflow:auto;font-size:12px;line-height:1.5"></div>
    </div>
  `;
  modal.addEventListener('click', (e) => {
    if (e.target === modal) modal.classList.remove('show');
  });
  modal.querySelector('#cp-diff-close').addEventListener('click', () => modal.classList.remove('show'));
  document.body.appendChild(modal);
  return modal;
}

function renderColoredDiffHtml(unifiedDiff) {
  const raw = String(unifiedDiff || '');
  if (!raw.trim()) {
    return '<div class="mono" style="color:var(--muted);padding:10px">(empty diff)</div>';
  }
  const lines = raw.replace(/\r\n/g, '\n').split('\n');
  let curFileIdx = 0;
  return lines.map((line) => {
    if (line.startsWith('diff --git ')) {
      const m = line.match(/^diff --git a\/(.+?) b\/(.+)$/);
      const filePath = m ? m[2] : line.slice(11);
      const anchorId = `cp-diff-file-${curFileIdx++}`;
      return `<div id="${anchorId}" data-diff-file="${esc(filePath)}" style="margin-top:8px;padding:4px 8px;background:rgba(88,166,255,.12);border-top:1px solid var(--border);border-bottom:1px solid var(--border);color:var(--accent);font-weight:700">${esc(line)}</div>`;
    }
    if (line.startsWith('@@')) {
      return `<div style="padding:1px 8px;background:rgba(57,210,192,.10);color:var(--cyan)">${esc(line)}</div>`;
    }
    if (line.startsWith('+++') || line.startsWith('---')) {
      return `<div style="padding:1px 8px;color:var(--muted);font-weight:600">${esc(line)}</div>`;
    }
    if (line.startsWith('+')) {
      return `<div style="padding:1px 8px;background:rgba(63,185,80,.13);color:var(--green)">${esc(line)}</div>`;
    }
    if (line.startsWith('-')) {
      return `<div style="padding:1px 8px;background:rgba(248,81,73,.13);color:var(--red)">${esc(line)}</div>`;
    }
    return `<div style="padding:1px 8px;color:var(--text)">${esc(line || ' ')}</div>`;
  }).join('');
}

export async function openDiffApprovalModal(runId, onDecided = null) {
  const modal = ensureDiffModal();
  const titleEl = modal.querySelector('#cp-diff-title');
  const bodyEl = modal.querySelector('#cp-diff-body');
  titleEl.textContent = runId;
  bodyEl.innerHTML = '<div class="loading">Loading live worktree diff &amp; risk evaluation...</div>';
  modal.classList.add('show');

  const { data } = await apiJson(`/api/runs/${encodeURIComponent(runId)}/diff`);
  if (!data || !data.ok) {
    bodyEl.innerHTML = `<div style="color:var(--red)">❌ ${esc(data?.error || 'Diff unavailable')}</div>`;
    return;
  }

  const m = data.manifest || {};
  const risk = data.risk || {};
  const files = m.changed_files || [];
  const staleBanner = data.diff_stale
    ? `<div style="background:rgba(239,68,68,.12);border:1px solid var(--red);border-radius:6px;padding:8px;margin-bottom:10px;color:var(--red)">
         ⚠️ <strong>DIFF STALE (AC-22):</strong> Worktree hash drifted since verification (${esc((data.verified_diff_hash || '').slice(0, 12))} ≠ ${esc((data.live_diff_hash || '').slice(0, 12))}). Merge is blocked!
       </div>`
    : '';

  bodyEl.innerHTML = `
    ${staleBanner}
    <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:10px">
      <span class="mono" style="padding:2px 8px;border:1px solid var(--border);border-radius:6px">branch: ${esc(data.worktree_branch || '—')}</span>
      <span class="mono" style="padding:2px 8px;border:1px solid var(--border);border-radius:6px">diff_hash: ${esc((data.live_diff_hash || '').slice(0, 16))}</span>
      <span class="mono" style="padding:2px 8px;border:1px solid ${risk.risk_level === 'high' ? 'var(--red)' : risk.risk_level === 'medium' ? 'var(--yellow)' : 'var(--green)'};border-radius:6px">
        risk: ${esc(risk.risk_level || 'unknown')} (${m.files_changed_count || 0} files / ${m.lines_changed_count || 0} lines)
      </span>
    </div>
    ${(risk.reasons || []).length ? `<div style="font-size:11px;color:var(--yellow);margin-bottom:8px">Policy notes: ${esc(risk.reasons.join(' · '))}</div>` : ''}
    <div style="margin-bottom:10px">
      <div style="font-weight:600;margin-bottom:4px">Changed Files (${files.length}) <span style="font-weight:400;font-size:10.5px;color:var(--muted)">(click để nhảy tới diff)</span></div>
      ${files.map((f) => `
        <button type="button" class="mono" data-jump-file="${esc(f.path)}" style="display:flex;justify-content:space-between;align-items:center;width:100%;text-align:left;background:transparent;border:none;border-bottom:1px solid var(--border);color:var(--text);font-size:11px;padding:4px 6px;cursor:pointer">
          <span><span style="color:var(--accent)">[${esc(f.status)}]</span> ${esc(f.path)}</span>
          <span><span style="color:var(--green)">+${f.lines_added || 0}</span> <span style="color:var(--red)">-${f.lines_deleted || 0}</span></span>
        </button>
      `).join('') || '<div style="color:var(--muted)">No changed files</div>'}
    </div>
    <details open id="cp-diff-details" style="margin-bottom:12px">
      <summary style="cursor:pointer;font-weight:600;margin-bottom:6px">Unified Diff ${m.diff_truncated ? '(truncated at 256KB)' : ''}</summary>
      <div id="cp-diff-code" class="mono" style="white-space:pre-wrap;word-break:break-word;background:var(--bg);border:1px solid var(--border);border-radius:6px;max-height:320px;overflow:auto;font-size:11px;line-height:1.45">${renderColoredDiffHtml(m.unified_diff)}</div>
    </details>
    <div style="display:flex;flex-direction:column;gap:8px;border-top:1px solid var(--border);padding-top:10px">
      <input id="cp-approval-reason" class="input-dark" placeholder="Optional reason / feedback (for Request Changes or Audit Trail)..." style="width:100%;font-size:12px;padding:6px 8px">
      <div style="display:flex;flex-wrap:wrap;gap:6px">
        <button class="btn btn-xs btn-primary" data-appr-action="approve_merge" ${data.diff_stale ? 'disabled' : ''}>✅ Approve &amp; Merge</button>
        <button class="btn btn-xs" data-appr-action="export_branch" ${data.diff_stale ? 'disabled' : ''}>🌿 Export Branch</button>
        <button class="btn btn-xs" data-appr-action="request_changes">✏️ Request Changes</button>
        <button class="btn btn-xs" data-appr-action="discard" style="border-color:var(--red);color:var(--red)">🗑 Discard</button>
      </div>
      <div id="cp-approval-feedback" style="font-size:11px"></div>
    </div>
  `;

  bodyEl.querySelectorAll('[data-jump-file]').forEach((rowBtn) => {
    rowBtn.addEventListener('click', () => {
      const targetPath = rowBtn.dataset.jumpFile;
      const det = bodyEl.querySelector('#cp-diff-details');
      if (det) det.open = true;
      const sections = Array.from(bodyEl.querySelectorAll('[data-diff-file]'));
      const hit = sections.find((el) => el.dataset.diffFile === targetPath)
        || sections.find((el) => (el.dataset.diffFile || '').endsWith(targetPath));
      if (hit) {
        hit.scrollIntoView({ behavior: 'smooth', block: 'start' });
        hit.style.outline = '1px solid var(--accent)';
        setTimeout(() => { hit.style.outline = ''; }, 1400);
      }
    });
  });

  let decidedTerminally = false;
  const allActionBtns = Array.from(bodyEl.querySelectorAll('[data-appr-action]'));
  allActionBtns.forEach((btn) => {
    btn.addEventListener('click', async () => {
      if (decidedTerminally) return;
      const action = btn.dataset.apprAction;
      const reason = bodyEl.querySelector('#cp-approval-reason')?.value || '';
      const fb = bodyEl.querySelector('#cp-approval-feedback');
      allActionBtns.forEach((b) => { b.disabled = true; });
      if (fb) fb.innerHTML = `<span style="color:var(--muted)">Executing ${esc(action)}...</span>`;
      try {
        const { status, data: res } = await apiJson(`/api/runs/${encodeURIComponent(runId)}/approve`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            action,
            expected_diff_hash: data.live_diff_hash,
            reason,
          }),
        });
        if (res.ok) {
          if (fb) fb.innerHTML = `<span style="color:var(--green)">✅ ${esc(action)} succeeded (${esc(res.integration_status || res.status || 'done')})</span>`;
          if (typeof window.toast === 'function') window.toast(`✅ ${action} completed`);
          if (['approve_merge', 'export_branch', 'discard'].includes(action)) {
            decidedTerminally = true;
          }
          if (typeof onDecided === 'function') onDecided(res);
        } else {
          if (fb) fb.innerHTML = `<span style="color:var(--red)">❌ [${status}] ${esc(res.error || 'Action failed')}</span>`;
        }
      } catch (err) {
        if (fb) fb.innerHTML = `<span style="color:var(--red)">❌ ${esc(err.message)}</span>`;
      } finally {
        if (!decidedTerminally) {
          allActionBtns.forEach((b) => {
            const isStaleBlocked = data.diff_stale && ['approve_merge', 'export_branch'].includes(b.dataset.apprAction);
            b.disabled = Boolean(isStaleBlocked);
          });
        }
      }
    });
  });
}

export async function renderFindingsPanel(container, projectSlug) {
  if (!container || !projectSlug) return;
  container.innerHTML = '<div style="font-size:11px;color:var(--muted)">Loading findings...</div>';
  const { data } = await apiJson(`/api/findings?project=${encodeURIComponent(projectSlug)}&limit=15`);
  if (!data || !data.ok) {
    container.innerHTML = `<div style="font-size:11px;color:var(--muted)">${esc(data?.error || 'Unavailable')}</div>`;
    return;
  }
  const rows = data.findings || [];
  if (!rows.length) {
    container.innerHTML = '<div style="font-size:11px;color:var(--muted)">Không có Finding nào đang mở.</div>';
    return;
  }
  container.innerHTML = rows.map((f) => `
    <div style="padding:6px 8px;border:1px solid var(--border);border-radius:6px;background:var(--bg);margin-bottom:4px;font-size:11px">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
        <span style="min-width:0"><strong>[${esc(f.severity)}]</strong> ${esc(f.category)} ${f.feature_id ? '· ' + esc(f.feature_id) : ''}</span>
        <span class="mono" style="color:var(--muted);flex-shrink:0;white-space:nowrap">×${f.occurrence_count} · ${esc(f.status)}</span>
      </div>
    </div>
  `).join('');
}

window.sfDiffApproval = {
  openDiffApprovalModal,
  renderFindingsPanel,
};
