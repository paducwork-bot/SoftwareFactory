// SoftwareFactory Control Plane — Full Phases 1–4 Dashboard, Operations, Policy & Persistent Chat UI (v4.0.1)
// Zero build tooling; consumes verified Control Plane APIs with Auth + CSRF headers.

import { openDiffApprovalModal } from './diff-approval.js?v=3';
import { renderAntigravityChat } from './agent-chat.js?v=28';
import { mountMissionControl, stopMissionControlPolling } from './mission-control.js?v=5';
import { mountKaizenControl } from './kaizen-control.js?v=13';

const CSRF_HEADER = { 'X-SF-Requested-With': 'SoftwareFactory' };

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

async function cpApi(url, opts = {}) {
  const headers = { ...CSRF_HEADER, ...(opts.headers || {}) };
  const res = await fetch(url, { ...opts, headers, credentials: 'same-origin' });
  if (res.status === 401) {
    window.location.href = '/login';
    throw new Error('Unauthorized');
  }
  const data = await res.json().catch(() => ({ ok: false, error: `HTTP ${res.status}` }));
  return { status: res.status, data };
}

function pill(label, colorVar = 'var(--muted)') {
  return `<span class="mono" style="display:inline-flex;align-items:center;padding:2px 8px;border-radius:10px;font-size:11px;line-height:1.35;white-space:nowrap;border:1px solid ${colorVar};color:${colorVar}">${esc(label)}</span>`;
}

function statusColor(st) {
  const m = {
    succeeded: 'var(--green)', passed: 'var(--green)', done: 'var(--green)', merged: 'var(--green)',
    approved: 'var(--green)', auto_approved: 'var(--green)', normal: 'var(--green)',
    running: 'var(--accent)', starting: 'var(--accent)', claimed: 'var(--accent)', in_progress: 'var(--accent)',
    queued: 'var(--yellow)', warn: 'var(--yellow)', awaiting_approval: 'var(--yellow)', pending: 'var(--yellow)', exported: 'var(--cyan)',
    failed: 'var(--red)', blocked: 'var(--red)', critical: 'var(--red)', timed_out: 'var(--red)', rejected: 'var(--red)',
  };
  return m[st] || 'var(--muted)';
}

function fmtTokens(n) {
  if (n == null) return '—';
  if (n >= 1e6) return (n / 1e6).toFixed(2) + 'M';
  if (n >= 1e3) return (n / 1e3).toFixed(1) + 'K';
  return String(n);
}

function fmtElapsed(ms, precise = false) {
  if (ms == null || Number.isNaN(Number(ms))) return '—';
  const totalSec = Math.max(0, Number(ms) / 1000);
  if (totalSec < 60) return precise ? `${totalSec.toFixed(1)}s` : `${Math.floor(totalSec)}s`;
  const mins = Math.floor(totalSec / 60);
  const secs = Math.floor(totalSec % 60);
  if (mins < 60) return `${mins}m ${String(secs).padStart(2, '0')}s`;
  const hrs = Math.floor(mins / 60);
  return `${hrs}h ${String(mins % 60).padStart(2, '0')}m`;
}

function fmtLocalTime(isoStr) {
  if (!isoStr) return '—';
  const raw = String(isoStr).trim();
  const normalized = /([zZ]|[+-]\d{2}:?\d{2})$/.test(raw) ? raw : raw.replace(' ', 'T') + 'Z';
  const d = new Date(normalized);
  if (Number.isNaN(d.getTime())) return raw.slice(0, 19).replace('T', ' ');
  const now = new Date();
  const pad = (n) => String(n).padStart(2, '0');
  const timePart = `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  if (sameDay) return `Hôm nay ${timePart}`;
  return `${pad(d.getDate())}/${pad(d.getMonth() + 1)} ${timePart}`;
}

function friendlyExecStatus(st) {
  switch (String(st || '').toLowerCase()) {
    case 'running':
      return { label: '● Đang chạy', color: 'var(--accent)' };
    case 'starting':
    case 'claimed':
      return { label: '● Đang khởi tạo', color: 'var(--accent)' };
    case 'queued':
      return { label: '⏳ Đang chờ', color: 'var(--yellow)' };
    case 'cancelling':
      return { label: '⏹ Đang dừng...', color: 'var(--yellow)' };
    case 'succeeded':
      return { label: '✓ Hoàn tất', color: 'var(--green)' };
    case 'timed_out':
      return { label: '⏱ Quá giờ', color: 'var(--red)' };
    case 'failed':
      return { label: '✕ Lỗi', color: 'var(--red)' };
    case 'cancelled':
      return { label: '⏹ Đã hủy', color: 'var(--muted)' };
    case 'interrupted':
      return { label: '⚡ Bị ngắt', color: 'var(--yellow)' };
    default:
      return { label: st || 'unknown', color: 'var(--muted)' };
  }
}

function friendlyRunKind(r) {
  const k = String(r.kind || r.run_kind || '').toLowerCase();
  const prof = String(r.execution_profile || '').toLowerCase();
  if (k === 'mission' || r.source === 'mission_agent') return 'Mission AI';
  if (k === 'kaizen' || r.source === 'kaizen_director') return 'Kaizen 3D';
  if (k === 'planning' || k === 'planning_turn' || prof === 'planning') return 'Planning';
  if (k === 'chat_qa') return 'Chat';
  if (k === 'cli_playground' || prof === 'cli') return 'AI CLI';
  if (prof === 'review') return 'Review';
  if (prof === 'fix') return 'Fix';
  if (prof === 'build') return 'Build';
  if (prof === 'investigate') return 'Chat / Đọc';
  return prof || 'Run';
}

const ACTIVE_EXEC_STATUSES = new Set(['queued', 'claimed', 'starting', 'running', 'cancelling']);

let cpPollTimer = null;
let cpTickTimer = null;
let cpBadgeTimer = null;
let cpLiveRunsSnapshot = [];
let cpLiveFetchedAt = 0;
let cpLastActiveIds = new Set();
let cpHistoryOpen = false;
let cpOpsOpen = false;
let cpHistoryFilter = 'all';
let cpCachedHistoryRuns = [];
let cpCachedOpenFindings = 0;

function updateNavCpBadge(activeCount, openFindingsCount = cpCachedOpenFindings) {
  const navBadge = document.getElementById('nav-cp-badge');
  if (!navBadge) return;
  const act = Number(activeCount || 0);
  if (act > 0) {
    navBadge.textContent = `${act} đang chạy`;
    navBadge.classList.add('is-running');
  } else {
    navBadge.textContent = `${Number(openFindingsCount || 0)} fnd`;
    navBadge.classList.remove('is-running');
  }
}

function stopControlPlaneLiveTimers() {
  stopMissionControlPolling();
  if (cpPollTimer) {
    clearTimeout(cpPollTimer);
    cpPollTimer = null;
  }
  if (cpTickTimer) {
    clearInterval(cpTickTimer);
    cpTickTimer = null;
  }
}

function isControlPlanePageActive() {
  return Boolean(document.getElementById('page-control-plane')?.classList.contains('active'));
}

function ensureSidebarLiveBadgePolling() {
  if (cpBadgeTimer) return;
  cpBadgeTimer = setInterval(async () => {
    if (document.hidden || isControlPlanePageActive()) return;
    try {
      const { status: bSt, data } = await cpApi('/api/runs/active');
      if (bSt === 404) {
        clearInterval(cpBadgeTimer);
        cpBadgeTimer = null;
        return;
      }
      if (data && data.ok) {
        updateNavCpBadge(data.count || 0, cpCachedOpenFindings);
      }
    } catch (_) {}
  }, 8000);
}

// ── 1. Dashboard Overview Strip (Phases 1–4 Live Telemetry + 3 North-Star KPIs) ──

let _cpStripInFlight = null;

export async function renderDashboardControlPlaneStrip() {
  const el = document.getElementById('dash-cp-strip');
  const navBadge = document.getElementById('nav-cp-badge');
  if (!el && !navBadge) return;
  if (_cpStripInFlight) return _cpStripInFlight;
  _cpStripInFlight = (async () => {
    try {
      const [{ data: st }, { data: fnd }] = await Promise.all([
        cpApi('/api/control-plane/status'),
        cpApi('/api/findings?status=open&limit=50'),
      ]);
      if (!st || !st.ok) {
        if (el) el.style.display = 'none';
        return;
      }
      cpCachedOpenFindings = (fnd && fnd.ok && Array.isArray(fnd.findings)) ? fnd.findings.length : 0;
      updateNavCpBadge(st.active_runs || 0, cpCachedOpenFindings);
      ensureSidebarLiveBadgePolling();
      if (el) el.style.display = 'none';
    } catch (_) {
      if (el) el.style.display = 'none';
    } finally {
      _cpStripInFlight = null;
    }
  })();
  return _cpStripInFlight;
}

function renderActiveRunsListHtml(activeRuns) {
  if (!activeRuns.length) {
    return `
      <div class="cp-live-empty">
        <span style="color:var(--green);font-weight:700">✓</span>
        <span>Hiện không có lượt nào đang chạy. Mọi tiến trình AI (Chat, Planning, AI CLI, Control Plane) đang hoạt động sẽ xuất hiện trực tiếp tại đây.</span>
      </div>
    `;
  }
  return `
    <div class="cp-live-list">
      ${activeRuns.map((r) => {
        const stInfo = friendlyExecStatus(r.execution_status);
        const kindLabel = friendlyRunKind(r);
        const isPlan = r.kind === 'planning' || r.execution_profile === 'planning';
        const roundTag = isPlan && r.planning_round > 0
          ? `Vòng ${r.planning_round}${r.planning_total_rounds > 0 ? '/' + r.planning_total_rounds : ''}`
          : '';
        const titleTarget = [
          r.project_slug || 'factory',
          r.feature_id || r.conversation_title || '',
        ].filter(Boolean).join(' · ');
        const modelStr = [r.adapter_id, r.model].filter(Boolean).join(' · ');
        const participantsHtml = isPlan && Array.isArray(r.participants_status) && r.participants_status.length
          ? `<div style="display:flex;gap:4px;flex-wrap:wrap;margin-top:2px">${r.participants_status.map((p) => {
              const pCol = p.status === 'running' ? 'var(--accent)' : p.status === 'done' ? 'var(--green)' : 'var(--muted)';
              const pIcon = p.status === 'running' ? '● ' : p.status === 'done' ? '✓ ' : '';
              return `<span class="mono" style="font-size:10px;padding:1px 6px;border-radius:8px;border:1px solid ${pCol};color:${pCol}">${esc(pIcon + (p.name || p.role || p.adapter_id || 'agent'))}</span>`;
            }).join('')}</div>`
          : '';
        const cancellingCls = r.execution_status === 'cancelling' ? 'is-cancelling' : '';
        return `
          <div class="cp-live-row ${cancellingCls}" data-live-row="${esc(r.id)}">
            <div class="cp-live-main">
              <div class="cp-live-top">
                ${pill(stInfo.label, stInfo.color)}
                <span class="tag">${esc(kindLabel)}${roundTag ? ' · ' + esc(roundTag) : ''}</span>
                <strong class="mono" style="font-size:12px">${esc(titleTarget)}</strong>
                ${r.queued_followups > 0 ? `<span class="mono" style="font-size:10.5px;color:var(--yellow)">+${esc(r.queued_followups)} chờ tiếp</span>` : ''}
              </div>
              ${r.prompt_preview ? `<div class="cp-live-prompt" title="${esc(r.prompt_preview)}">${esc(r.prompt_preview)}</div>` : ''}
              <div class="cp-live-stage">
                <span>${esc(r.stage || 'Đang xử lý...')}</span>
                ${r.steps > 0 ? `<span class="mono">· ${esc(r.steps)} bước</span>` : ''}
                ${modelStr ? `<span class="mono">· ${esc(modelStr)}</span>` : ''}
              </div>
              ${participantsHtml}
            </div>
            <div class="cp-live-right">
              <span class="cp-live-elapsed mono" data-live-elapsed="${esc(r.id)}" data-base-ms="${Number(r.elapsed_ms || 0)}">${esc(fmtElapsed(r.elapsed_ms || 0))}</span>
              <div class="cp-actions-wrap">
                ${r.conversation_id ? `<button class="btn btn-xs" data-live-open-conv="${esc(r.conversation_id)}" title="Mở cuộc hội thoại đang chạy">💬 Mở chat</button>` : ''}
                ${r.source === 'cp_run' ? `<button class="btn btn-xs" data-live-replay="${esc(r.id)}" title="Xem chi tiết run">🔎 Xem</button>` : ''}
                ${r.cancellable ? `<button class="btn btn-xs" style="color:var(--red);border-color:rgba(248,81,73,.4)" data-live-cancel="${esc(r.id)}" ${r.execution_status === 'cancelling' ? 'disabled' : ''}>⏹ Dừng</button>` : ''}
              </div>
            </div>
          </div>
        `;
      }).join('')}
    </div>
  `;
}

function renderHistorySummaryHtml(historyRuns) {
  const okCount = historyRuns.filter((r) => r.execution_status === 'succeeded').length;
  const errCount = historyRuns.filter((r) => ['failed', 'timed_out', 'interrupted'].includes(r.execution_status)).length;
  const latestTs = historyRuns[0]?.created_at ? fmtLocalTime(historyRuns[0].created_at) : '';
  return `
    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
      <strong>🗂️ Lịch sử đã chạy (${historyRuns.length})</strong>
      ${okCount > 0 ? `<span class="mono" style="font-size:11px;color:var(--green)">${okCount} hoàn tất</span>` : ''}
      ${errCount > 0 ? `<span class="mono" style="font-size:11px;color:var(--red)">· ${errCount} lỗi/quá giờ</span>` : ''}
      ${latestTs ? `<span class="mono" style="font-size:11px;color:var(--muted)">· Gần nhất: ${esc(latestTs)}</span>` : ''}
    </div>
    <div style="display:flex;align-items:center;gap:6px;font-size:11.5px;color:var(--muted)">
      <span>Bấm để mở/thu gọn</span>
      <span class="cp-history-chevron">▾</span>
    </div>
  `;
}

function renderHistoryBodyHtml(historyRuns, filter = 'all') {
  const filtered = historyRuns.filter((r) => {
    if (filter === 'ok') return r.execution_status === 'succeeded';
    if (filter === 'err') return ['failed', 'timed_out', 'cancelled', 'interrupted'].includes(r.execution_status);
    return true;
  });
  const okCount = historyRuns.filter((r) => r.execution_status === 'succeeded').length;
  const errCount = historyRuns.filter((r) => ['failed', 'timed_out', 'cancelled', 'interrupted'].includes(r.execution_status)).length;
  return `
    <div class="cp-history-filters">
      <button type="button" class="cp-filter-btn ${filter === 'all' ? 'active' : ''}" data-cp-hist-filter="all">Tất cả (${historyRuns.length})</button>
      <button type="button" class="cp-filter-btn ${filter === 'ok' ? 'active' : ''}" data-cp-hist-filter="ok">Hoàn tất (${okCount})</button>
      <button type="button" class="cp-filter-btn ${filter === 'err' ? 'active' : ''}" data-cp-hist-filter="err">Lỗi / Quá giờ / Hủy (${errCount})</button>
    </div>
    <div class="table-wrap">
      <table class="cp-runs-table">
        <thead><tr><th>Dự án / Nội dung</th><th>Loại</th><th>Adapter</th><th>Trạng thái</th><th>Token / Thời gian</th><th style="text-align:right">Thao tác</th></tr></thead>
        <tbody>
          ${filtered.map((r) => {
            const stInfo = friendlyExecStatus(r.execution_status);
            const titleLine = r.work_item_title
              ? `${r.project_slug} · ${r.work_item_title}`
              : `${r.project_slug} / ${r.feature_id || 'project'}`;
            const showVerif = r.verification_status && !['skipped', 'not_run'].includes(r.verification_status);
            const showAppr = r.approval_status && r.approval_status !== 'not_required';
            const showInt = r.work_item_integration_status && !['not_applicable', 'not_started'].includes(r.work_item_integration_status);
            const adapterLabel = [r.adapter_id, r.model].filter(Boolean).join(' · ');
            return `
              <tr>
                <td>
                  <div class="cp-run-title" style="max-width:380px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(titleLine)}">${esc(titleLine)}</div>
                  <div class="cp-run-meta mono">${esc(fmtLocalTime(r.created_at))} · <span title="${esc(r.id)}">${esc((r.id || '').slice(0, 22))}</span></div>
                </td>
                <td style="white-space:nowrap"><span class="tag">${esc(friendlyRunKind(r))}</span></td>
                <td class="mono" style="font-size:11.5px;white-space:nowrap;max-width:190px;overflow:hidden;text-overflow:ellipsis" title="${esc(adapterLabel)}">${esc(adapterLabel)}</td>
                <td>
                  <div class="cp-axes-wrap">
                    ${pill(stInfo.label, stInfo.color)}
                    ${showVerif ? pill('verif:' + r.verification_status, statusColor(r.verification_status)) : ''}
                    ${showAppr ? pill('appr:' + r.approval_status, statusColor(r.approval_status)) : ''}
                    ${showInt ? pill('int:' + r.work_item_integration_status, statusColor(r.work_item_integration_status)) : ''}
                  </div>
                </td>
                <td class="mono" style="font-size:11.5px;white-space:nowrap">${fmtTokens(r.total_tokens)} · ${fmtElapsed(r.duration_ms, true)}</td>
                <td style="text-align:right;white-space:nowrap">
                  <div class="cp-actions-wrap">
                    ${r.worktree_path ? `<button class="btn btn-xs" data-cp-diff="${esc(r.id)}">🔀 Diff</button>` : ''}
                    <button class="btn btn-xs" data-cp-replay="${esc(r.id)}" title="Xem chi tiết prompt, token và log sự kiện">🔎 Chi tiết</button>
                  </div>
                </td>
              </tr>
            `;
          }).join('') || '<tr><td colspan="6" style="color:var(--muted);text-align:center">Không có lượt chạy nào trong bộ lọc này.</td></tr>'}
        </tbody>
      </table>
    </div>
  `;
}

function bindActiveRunsActions(container) {
  if (!container) return;
  container.querySelectorAll('[data-live-open-conv]').forEach((b) => {
    b.addEventListener('click', () => {
      const convId = b.dataset.liveOpenConv;
      if (convId && typeof window.navigateTo === 'function') {
        window.navigateTo('dashboard', { convId });
      }
    });
  });
  container.querySelectorAll('[data-live-replay]').forEach((b) => {
    b.addEventListener('click', () => window.sfControlPlane?.openReplayModal(b.dataset.liveReplay));
  });
  container.querySelectorAll('[data-live-cancel]').forEach((b) => {
    b.addEventListener('click', async () => {
      const runId = b.dataset.liveCancel;
      if (!runId) return;
      b.disabled = true;
      const { data } = await cpApi(`/api/runs/active/${encodeURIComponent(runId)}/cancel`, { method: 'POST', body: '{}' });
      if (typeof window.toast === 'function') {
        window.toast(data?.ok ? '⏹ Đã gửi lệnh dừng tiến trình' : `⚠️ ${data?.error || 'Không thể dừng'}`);
      }
      pollActiveRunsNow();
    });
  });
}

function bindHistoryActions(root) {
  if (!root) return;
  const histBody = root.querySelector('#cp-history-body');
  if (!histBody) return;
  histBody.querySelectorAll('[data-cp-hist-filter]').forEach((b) => {
    b.addEventListener('click', () => {
      cpHistoryFilter = b.dataset.cpHistFilter || 'all';
      histBody.innerHTML = renderHistoryBodyHtml(cpCachedHistoryRuns, cpHistoryFilter);
      bindHistoryActions(root);
    });
  });
  histBody.querySelectorAll('[data-cp-replay]').forEach((b) => {
    b.addEventListener('click', () => window.sfControlPlane?.openReplayModal(b.dataset.cpReplay));
  });
  histBody.querySelectorAll('[data-cp-diff]').forEach((b) => {
    b.addEventListener('click', () => openDiffApprovalModal(b.dataset.cpDiff, () => loadControlPlanePage()));
  });
}

function syncLiveElapsedTick() {
  if (cpTickTimer) {
    clearInterval(cpTickTimer);
    cpTickTimer = null;
  }
  if (!cpLiveRunsSnapshot.length || !isControlPlanePageActive()) return;
  cpTickTimer = setInterval(() => {
    if (!isControlPlanePageActive() || !cpLiveRunsSnapshot.length) {
      clearInterval(cpTickTimer);
      cpTickTimer = null;
      return;
    }
    if (document.hidden) return;
    const delta = Math.max(0, Date.now() - cpLiveFetchedAt);
    document.querySelectorAll('#cp-active-runs-body [data-live-elapsed]').forEach((el) => {
      const base = Number(el.dataset.baseMs || 0);
      el.textContent = fmtElapsed(base + delta);
    });
  }, 1000);
}

let _cpLastActiveRunsSig = null;

function patchActiveRunsDom(activeRuns) {
  cpLiveRunsSnapshot = activeRuns;
  cpLiveFetchedAt = Date.now();
  updateNavCpBadge(activeRuns.length, cpCachedOpenFindings);

  const countEl = document.getElementById('cp-live-count');
  const dotEl = document.getElementById('cp-live-dot');
  const bodyEl = document.getElementById('cp-active-runs-body');
  if (countEl) countEl.textContent = String(activeRuns.length);
  if (dotEl) dotEl.classList.toggle('is-live', activeRuns.length > 0);
  const nextSig = JSON.stringify(activeRuns.map((r) => [
    r.id, r.execution_status, r.stage, r.steps, r.queued_followups, r.planning_phase, r.planning_round,
    (r.participants_status || []).map((p) => `${p.name}:${p.status}`).join(','),
  ]));
  if (bodyEl && (nextSig !== _cpLastActiveRunsSig || !bodyEl.childElementCount)) {
    _cpLastActiveRunsSig = nextSig;
    bodyEl.innerHTML = renderActiveRunsListHtml(activeRuns);
    bindActiveRunsActions(bodyEl);
  }
  syncLiveElapsedTick();
}

async function refreshHistoryInPlace() {
  const root = document.getElementById('cp-page-body');
  if (!root || !isControlPlanePageActive()) return;
  try {
    const { data } = await cpApi('/api/runs?limit=40');
    if (!data || !data.ok) return;
    cpCachedHistoryRuns = (data.runs || []).filter((r) => !ACTIVE_EXEC_STATUSES.has(String(r.execution_status || '').toLowerCase()));
    const sumEl = root.querySelector('#cp-history-summary');
    const bodyEl = root.querySelector('#cp-history-body');
    if (sumEl) sumEl.innerHTML = renderHistorySummaryHtml(cpCachedHistoryRuns);
    if (bodyEl) {
      bodyEl.innerHTML = renderHistoryBodyHtml(cpCachedHistoryRuns, cpHistoryFilter);
      bindHistoryActions(root);
    }
  } catch (_) {}
}

async function pollActiveRunsNow() {
  if (!isControlPlanePageActive()) {
    stopControlPlaneLiveTimers();
    return;
  }
  if (!document.hidden) {
    try {
      const { status: pollStatus, data } = await cpApi('/api/runs/active');
      if (pollStatus === 404) {
        stopControlPlaneLiveTimers();
        return;
      }
      if (data && data.ok && isControlPlanePageActive()) {
        const nextActive = Array.isArray(data.active_runs) ? data.active_runs : [];
        const nextIds = new Set(nextActive.map((r) => r.id));
        const anyFinished = Array.from(cpLastActiveIds).some((id) => !nextIds.has(id));
        cpLastActiveIds = nextIds;
        patchActiveRunsDom(nextActive);
        if (anyFinished) {
          refreshHistoryInPlace();
        }
      }
    } catch (_) {}
  }
  scheduleControlPlaneLivePoll();
}

function scheduleControlPlaneLivePoll() {
  if (cpPollTimer) {
    clearTimeout(cpPollTimer);
    cpPollTimer = null;
  }
  if (!isControlPlanePageActive()) return;
  const delayMs = cpLiveRunsSnapshot.length > 0 ? 2500 : 5000;
  cpPollTimer = setTimeout(() => {
    pollActiveRunsNow();
  }, delayMs);
}

// ── 2. Full Control Plane Operations Page (/control-plane) ──

export async function loadControlPlanePage() {
  stopControlPlaneLiveTimers();
  const root = document.getElementById('cp-page-body');
  if (!root) return;
  root.innerHTML = '<div class="loading"><span class="spinner"></span> Loading Execution Control Plane...</div>';

  try {
    const [stR, runsR, fndR, kpiR, dagR, learnR, projR] = await Promise.all([
      cpApi('/api/control-plane/status'),
      cpApi('/api/runs?limit=40'),
      cpApi('/api/findings?limit=50'),
      cpApi('/api/kpi/summary'),
      cpApi('/api/orchestration/dag'),
      cpApi('/api/learning/digest'),
      cpApi('/api/projects'),
    ]);

    const st = stR.data || {};
    const rawRuns = (runsR.data && runsR.data.runs) || [];
    const activeRuns = Array.isArray(runsR.data?.active_runs)
      ? runsR.data.active_runs
      : (Array.isArray(st.live_runs)
          ? st.live_runs
          : rawRuns.filter((r) => ACTIVE_EXEC_STATUSES.has(String(r.execution_status || '').toLowerCase())));
    const historyRuns = rawRuns.filter((r) => !ACTIVE_EXEC_STATUSES.has(String(r.execution_status || '').toLowerCase()));
    const findings = (fndR.data && fndR.data.findings) || [];
    cpCachedOpenFindings = findings.filter((f) => f.status === 'open').length;
    cpCachedHistoryRuns = historyRuns;
    cpLiveRunsSnapshot = activeRuns;
    cpLiveFetchedAt = Date.now();
    cpLastActiveIds = new Set(activeRuns.map((r) => r.id));
    updateNavCpBadge(activeRuns.length, cpCachedOpenFindings);
    ensureSidebarLiveBadgePolling();

    const kpi = kpiR.data || {};
    const ns = kpi.north_star_kpis || {};
    const tot = kpi.totals || {};
    const dag = dagR.data || { nodes: [], edges: [], ready_work_item_ids: [] };
    const learn = learnR.data || { recommendations: [], review_overrides_count: 0, recurring_failures: [] };
    const projects = Array.isArray(projR.data) ? projR.data : [];
    const gov = st.governor || {};
    const sg = st.sandbox_gate || {};
    const mStats = st.missions || {};
    const tc = st.toolchain || {};
    const govUnlimited = Boolean(
      gov.unlimited_concurrency || gov.admitted_concurrency == null || Number(gov.admitted_concurrency) < 0
    );
    const govMinRamGb = (Number(gov.min_available_ram_mb || 4096) / 1024).toFixed(0);
    const govHasBgTier = gov.admitted_background_concurrency != null;
    const govBgCap = govHasBgTier ? Number(gov.admitted_background_concurrency) : null;
    const govBgActive = Number(gov.active_background_slots || 0);
    const govInterActive = Number(gov.active_interactive_slots || 0);
    const govPendingBg = Number(gov.pending_background_runs || 0);
    const govReasons = Array.isArray(gov.reasons) ? gov.reasons : [];
    const govPlanSeq = gov.planning_extra_allowed === false && (gov.ram_pressure_level || 'normal') === 'warn';
    const govSlotLabel = (gov.ram_pressure_level === 'critical' || (!govUnlimited && Number(gov.admitted_concurrency) <= 0))
      ? `BLOCKED (≤ ${govMinRamGb} GB)`
      : (govHasBgTier
          ? `BG ${govBgActive}/${govBgCap} · Chat ${govUnlimited ? '∞' : gov.admitted_concurrency}`
          : (govUnlimited ? `∞ (RAM > ${govMinRamGb} GB)` : `${gov.admitted_concurrency} slots`));
    const govDetailParts = [
      `RAM ${gov.ram_available_mb ?? '—'} MB`,
      !govHasBgTier ? `BG ${govBgActive}` : '',
      `Chat ${govInterActive}`,
      govPlanSeq ? 'Plan: Seq' : '',
      govPendingBg > 0 ? `Queue ${govPendingBg}` : '',
      `Swap ${gov.swap_used_mb ?? 0} MB`,
      `Load ${gov.cpu_load_1m ?? '—'}`,
    ].filter(Boolean);
    const govReasonTitle = govReasons.length ? govReasons.join(' · ') : 'Resource Governor healthy';

    const projOpts = projects.map((p) => `<option value="${esc(p.name)}">${esc(p.name)} (${esc(p.status)})</option>`).join('');

    root.innerHTML = `
      <div class="cp-kpi-grid">
        <div class="card cp-kpi-card">
          <h3>Canonical DB (WD_BLACK)</h3>
          <div class="cp-kpi-val">
            <span class="cp-kpi-metric" style="color:var(--green)">${esc(st.volume?.name || 'WD_BLACK')} · ${esc(st.volume?.free_gib ?? '—')} GiB</span>
          </div>
          <div class="cp-kpi-sub cp-kpi-sub-ellipsis mono" title="${esc(st.volume?.db_path || '')}">${esc(st.volume?.db_path || '')}</div>
        </div>
        <div class="card cp-kpi-card" title="${esc(govReasonTitle)}">
          <h3>Resource Governor</h3>
          <div class="cp-kpi-val">
            <span class="cp-kpi-metric" style="color:${statusColor(gov.ram_pressure_level)}">${esc((gov.ram_pressure_level || 'normal').toUpperCase())} · ${esc(govSlotLabel)}</span>
          </div>
          <div class="cp-kpi-sub">
            ${govDetailParts.map((part) => `<span class="cp-nowrap">${esc(part)}</span>`).join(' · ')}
            ${govReasons.length ? `<div class="cp-kpi-sub-ellipsis" style="color:${statusColor(gov.ram_pressure_level)};margin-top:2px" title="${esc(govReasonTitle)}">${esc(govReasons[0])}</div>` : ''}
          </div>
        </div>
        <div class="card cp-kpi-card">
          <h3>Sandbox Gate (AC-26)</h3>
          <div class="cp-kpi-val">
            <span class="cp-kpi-metric" style="color:${sg.sandbox_verified ? 'var(--green)' : 'var(--yellow)'}">${sg.sandbox_verified ? '🛡️ VERIFIED' : '🔒 UNVERIFIED'}</span>
            <button class="btn btn-xs btn-primary" id="cp-pg-verify-sb">Verify Now</button>
          </div>
          <div class="cp-kpi-sub">Unattended repair: ${sg.unattended_repair_gate_open ? 'Gate Open' : 'Hard-Blocked'}</div>
        </div>
        <div class="card cp-kpi-card">
          <h3>Autonomous Missions</h3>
          <div class="cp-kpi-val">
            <span class="cp-kpi-metric" style="color:var(--accent)">${mStats.active_missions || 0} active · ${Number(mStats.best_parity_pct || 0).toFixed(1)}% max</span>
          </div>
          <div class="cp-kpi-sub">
            <span class="cp-nowrap">${mStats.total_missions || 0} missions (${mStats.total_iterations || 0} vòng)</span> · <span class="cp-nowrap">${tc.all_core_ready ? (tc.blackbox_login?.installed ? 'Auth+REA+PC+Dittu ✓' : 'REA+PC+Dittu ✓') : 'Check toolchain'}</span> · <span class="cp-nowrap">${fmtTokens(tot.all_runs_tokens || 0)} tok</span>
          </div>
        </div>
      </div>

      <!-- Phase 10: Zero-Human Autonomous Kaizen Factory -->
      <div id="cp-kaizen-control-root">
        <div class="card" style="margin-bottom:12px"><div class="loading"><span class="spinner"></span> Đang tải Autonomous Kaizen Factory...</div></div>
      </div>

      <!-- Phase 8: Long-Horizon Autonomous Mission Control -->
      <div id="cp-mission-control-root">
        <div class="card" style="margin-bottom:12px"><div class="loading"><span class="spinner"></span> Đang tải Long-Horizon Mission Control...</div></div>
      </div>

      <!-- Live Active Runs (Always visible, mixed with Mission Agents, Chat, Planning, AI CLI, CP Runs) -->
      <div class="card" style="margin-bottom:12px" id="cp-active-runs-card">
        <div class="cp-card-head">
          <h3>
            <span class="cp-live-dot ${activeRuns.length ? 'is-live' : ''}" id="cp-live-dot"></span>
            Đang chạy hiện tại (<span id="cp-live-count">${activeRuns.length}</span>)
          </h3>
          <div class="cp-inline-controls">
            <span class="mono" style="font-size:11px;color:var(--muted)">Tự cập nhật · Model Gateways: ${esc((st.verified_adapters || []).join(', ') || 'none')}</span>
          </div>
        </div>
        <div id="cp-active-runs-body">
          ${renderActiveRunsListHtml(activeRuns)}
        </div>
      </div>

      <!-- Archived / Completed Run History (Collapsed by default) -->
      <details class="cp-history-details" id="cp-history-details" ${cpHistoryOpen ? 'open' : ''}>
        <summary class="cp-history-summary" id="cp-history-summary">
          ${renderHistorySummaryHtml(historyRuns)}
        </summary>
        <div class="cp-history-body" id="cp-history-body">
          ${renderHistoryBodyHtml(historyRuns, cpHistoryFilter)}
        </div>
      </details>

      <!-- System Ops Drawer: Proactive Findings + DAG + Routines + Retention (Collapsed by default) -->
      <details class="cp-history-details" id="cp-ops-details" ${cpOpsOpen ? 'open' : ''}>
        <summary class="cp-history-summary">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <strong>⚙️ System Ops · Findings (${findings.length}) · DAG (${dag.nodes?.length || 0}) · Routines &amp; Retention</strong>
            <span class="mono" style="font-size:11px;color:var(--muted)">· Verified features: ${ns.verified_merged_features || 0}</span>
          </div>
          <div style="display:flex;align-items:center;gap:6px;font-size:11.5px;color:var(--muted)">
            <span>Bấm để mở/thu gọn</span>
            <span class="cp-history-chevron">▾</span>
          </div>
        </summary>
        <div class="cp-history-body">
          <div class="grid grid-2" style="margin-bottom:0">
            <div class="card" style="margin-bottom:0">
              <div class="cp-card-head">
                <h3>🔍 Proactive Findings (${findings.length})</h3>
                <div class="cp-inline-controls">
                  <select id="cp-obs-project" class="input-dark">${projOpts}</select>
                  <button class="btn btn-xs btn-primary" id="cp-obs-run">Observe</button>
                </div>
              </div>
              <div style="max-height:280px;overflow:auto;display:flex;flex-direction:column;gap:8px">
                ${findings.map((f) => `
                  <div class="cp-finding-row">
                    <div class="cp-finding-top">
                      <div class="cp-finding-title">
                        ${pill(f.severity, f.severity === 'critical' || f.severity === 'high' ? 'var(--red)' : f.severity === 'medium' ? 'var(--yellow)' : 'var(--muted)')}
                        <strong>${esc(f.project_slug)}</strong>
                        <span>· ${esc(f.category)}${f.feature_id ? ' (' + esc(f.feature_id) + ')' : ''}</span>
                      </div>
                      <span class="cp-finding-meta mono">×${f.occurrence_count} · ${esc(f.status)}</span>
                    </div>
                    <div class="mono" style="font-size:10.5px;color:var(--muted);margin-top:6px;line-height:1.45;word-break:break-word">${esc(JSON.stringify(f.evidence || {}).slice(0, 180))}</div>
                  </div>
                `).join('') || '<div style="color:var(--muted);font-size:12px">Chưa có Finding nào. Bấm Observe để quét read-only.</div>'}
              </div>
            </div>

            <div class="card" style="margin-bottom:0">
              <div class="cp-card-head">
                <h3>🕸️ Orchestration DAG, Routines &amp; Retention</h3>
              </div>
              <div class="cp-action-bar">
                <button class="btn btn-xs btn-primary" id="cp-trig-routine">⚙️ Run Maintenance Cycle</button>
                <button class="btn btn-xs" id="cp-ret-dry">🧹 Retention Dry-Run</button>
                <button class="btn btn-xs" id="cp-ret-exec" style="border-color:var(--yellow);color:var(--yellow)">🧹 Execute Retention</button>
              </div>
              <div style="font-size:12px;margin-bottom:10px;padding:8px 10px;background:var(--bg);border:1px solid var(--border);border-radius:7px">
                <strong>Work Item DAG:</strong> ${dag.nodes?.length || 0} work items · ${dag.edges?.length || 0} dependency edges · ${(dag.ready_work_item_ids || []).length} ready
              </div>
              <div id="cp-ops-output" class="mono" style="display:none;font-size:11px;background:var(--bg);border:1px solid var(--border);border-radius:7px;padding:8px;max-height:170px;overflow:auto;white-space:pre-wrap;margin-bottom:10px"></div>
              <div style="font-size:12px;font-weight:600;margin-bottom:6px">🧠 Continuous Learning Digest (Proposal-Only · ${learn.recommendations?.length || 0})</div>
              <div style="max-height:140px;overflow:auto;display:flex;flex-direction:column;gap:5px">
                ${(learn.recommendations || []).map((rec) => `
                  <div style="padding:6px 8px;border:1px solid var(--border);border-radius:6px;background:var(--bg);font-size:11.5px">
                    <strong>[${esc(rec.kind)}]</strong> ${esc(rec.suggestion)}
                  </div>
                `).join('') || '<div style="color:var(--muted);font-size:11.5px">Chưa có override_agent_review hoặc lỗi lặp lại nào cần đề xuất.</div>'}
              </div>
            </div>
          </div>
        </div>
      </details>
    `;

    root.querySelector('#cp-ops-details')?.addEventListener('toggle', (e) => {
      cpOpsOpen = Boolean(e.currentTarget.open);
    });

    const kzRoot = root.querySelector('#cp-kaizen-control-root');
    if (kzRoot) {
      mountKaizenControl(kzRoot, {
        projects,
        onMutated: () => {
          pollActiveRunsNow();
        },
      });
    }

    const mcRoot = root.querySelector('#cp-mission-control-root');
    if (mcRoot) {
      mountMissionControl(mcRoot, {
        onMutated: () => {
          pollActiveRunsNow();
        },
      });
    }

    root.querySelector('#cp-pg-verify-sb')?.addEventListener('click', async () => {
      const { data } = await cpApi('/api/sandbox/verify', { method: 'POST', body: '{}' });
      if (typeof window.toast === 'function') {
        window.toast(data?.report?.ok ? '🛡️ Sandbox AC-26 verified (7/7 PASS)' : `⚠️ ${data?.report?.error || 'Failed'}`);
      }
      loadControlPlanePage();
      renderDashboardControlPlaneStrip();
    });

    root.querySelector('#cp-history-details')?.addEventListener('toggle', (e) => {
      cpHistoryOpen = Boolean(e.currentTarget.open);
    });
    bindActiveRunsActions(root.querySelector('#cp-active-runs-body'));
    bindHistoryActions(root);
    syncLiveElapsedTick();
    scheduleControlPlaneLivePoll();

    root.querySelector('#cp-obs-run')?.addEventListener('click', async () => {
      const slug = root.querySelector('#cp-obs-project')?.value;
      if (!slug) return;
      const { data } = await cpApi(`/api/projects/${encodeURIComponent(slug)}/observe`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ trigger_source: 'manual' }),
      });
      if (typeof window.toast === 'function') {
        window.toast(data?.ok ? `🔍 Observed ${slug}: ${data.findings_created} new, ${data.findings_deduplicated} dedup` : `❌ ${data?.error}`);
      }
      loadControlPlanePage();
    });

    const opsOut = root.querySelector('#cp-ops-output');
    const showOps = (obj) => {
      if (!opsOut) return;
      opsOut.style.display = '';
      opsOut.textContent = JSON.stringify(obj, null, 2);
    };

    root.querySelector('#cp-trig-routine')?.addEventListener('click', async () => {
      const { data } = await cpApi('/api/routines/trigger', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ include_retention: false }),
      });
      showOps(data);
      if (typeof window.toast === 'function') window.toast(data?.deferred ? `⏸ Deferred: ${data.reason}` : '⚙️ Maintenance cycle completed');
    });

    root.querySelector('#cp-ret-dry')?.addEventListener('click', async () => {
      const { data } = await cpApi('/api/retention/run', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ dry_run: true }),
      });
      showOps(data);
    });

    root.querySelector('#cp-ret-exec')?.addEventListener('click', async () => {
      const { data } = await cpApi('/api/retention/run', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ dry_run: false }),
      });
      showOps(data);
      if (typeof window.toast === 'function') window.toast(`🧹 Retention done: ${data.deleted_log_files_count || 0} logs pruned`);
    });
  } catch (err) {
    root.innerHTML = `<div class="card" style="color:var(--red)">❌ ${esc(err.message)}</div>`;
  }
}

// ── 3. Unified Dashboard + Persistent Project Agent Chat (Home `/` & Project Tab) ──

export async function loadAgentChatPage(initialConvId = null) {
  const container = document.getElementById('cp-agent-chat-body');
  if (container) {
    await renderAntigravityChat(container, {
      fixedProjectSlug: null,
      initialConvId,
      showDashboardOverview: true,
    });
  }
}

export async function mountProjectChatTab(projectSlug) {
  const container = document.getElementById('pw-view-chat');
  if (container && projectSlug) await renderAntigravityChat(container, { fixedProjectSlug: projectSlug });
}

// ── 4. Project Workspace Governance & Policy Editor Tab ──

export async function mountProjectGovernanceTab(projectSlug) {
  const container = document.getElementById('pw-view-governance');
  if (!container || !projectSlug) return;
  const gen = (container._cpGovGen || 0) + 1;
  container._cpGovGen = gen;
  container.innerHTML = '<div class="loading"><span class="spinner"></span> Loading Project Autonomy &amp; Approval Policy...</div>';

  const [{ data: polR }, { data: fndR }, { data: kpiR }, { data: capsR }] = await Promise.all([
    cpApi(`/api/projects/${encodeURIComponent(projectSlug)}/policy`),
    cpApi(`/api/findings?project=${encodeURIComponent(projectSlug)}&limit=30`),
    cpApi(`/api/kpi/summary?project=${encodeURIComponent(projectSlug)}`),
    cpApi('/api/adapters/capabilities'),
  ]);
  if (container._cpGovGen !== gen || !container.isConnected) return;

  const p = (polR && polR.policy) || {};
  const findings = (fndR && fndR.findings) || [];
  const ns = (kpiR && kpiR.north_star_kpis) || {};
  const adapters = ((capsR && capsR.adapters) || []).filter((a) => Number(a.production_enabled) === 1);

  container.innerHTML = `
    <div class="grid grid-2">
      <div class="card">
        <div class="cp-card-head">
          <h3>⚙️ Autonomy &amp; Risk-Based Approval Policy (${esc(projectSlug)})</h3>
          <div class="cp-inline-controls">
            <button class="btn btn-xs btn-primary" id="gov-save-btn">💾 Save Policy</button>
          </div>
        </div>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;font-size:12px">
          <label style="display:flex;align-items:center;gap:6px"><input type="checkbox" id="gov-obs" ${p.autonomy_observe ? 'checked' : ''}> Autonomy: Observe (Read-Only)</label>
          <label style="display:flex;align-items:center;gap:6px"><input type="checkbox" id="gov-diag" ${p.autonomy_diagnose ? 'checked' : ''}> Autonomy: Diagnose (Findings)</label>
          <label style="display:flex;align-items:center;gap:6px"><input type="checkbox" id="gov-rep" ${p.autonomy_repair ? 'checked' : ''}> Autonomy: Proactive Repair (AC-26 gated)</label>
          <label style="display:flex;align-items:center;gap:6px"><input type="checkbox" id="gov-int" ${p.autonomy_integrate ? 'checked' : ''}> Autonomy: Auto-Integrate Low-Risk</label>
        </div>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:12px;font-size:12px">
          <div>
            <label style="display:block;color:var(--muted);margin-bottom:4px">Approval Mode (AC-16)</label>
            <select id="gov-appr-mode" class="input-dark" style="width:100%">
              <option value="human_required" ${p.approval_mode === 'human_required' ? 'selected' : ''}>human_required</option>
              <option value="auto_approve_low_risk" ${p.approval_mode === 'auto_approve_low_risk' ? 'selected' : ''}>auto_approve_low_risk</option>
            </select>
          </div>
          <div>
            <label style="display:block;color:var(--muted);margin-bottom:4px">Default Verified Adapter</label>
            <select id="gov-def-adapter" class="input-dark" style="width:100%">
              <option value="">System Best Verified</option>
              ${adapters.map((a) => `<option value="${esc(a.adapter_id)}" ${p.default_adapter === a.adapter_id ? 'selected' : ''}>${esc(a.adapter_id)}</option>`).join('')}
            </select>
          </div>
          <div>
            <label style="display:block;color:var(--muted);margin-bottom:4px">Max Auto-Merge Files</label>
            <input id="gov-max-files" type="number" class="input-dark" style="width:100%" value="${esc(p.max_auto_merge_files ?? 5)}">
          </div>
          <div>
            <label style="display:block;color:var(--muted);margin-bottom:4px">Max Auto-Merge Lines</label>
            <input id="gov-max-lines" type="number" class="input-dark" style="width:100%" value="${esc(p.max_auto_merge_lines ?? 250)}">
          </div>
          <div>
            <label style="display:block;color:var(--muted);margin-bottom:4px">Max Repair Attempts</label>
            <input id="gov-max-att" type="number" class="input-dark" style="width:100%" value="${esc(p.max_repair_attempts ?? 3)}">
          </div>
          <div>
            <label style="display:block;color:var(--muted);margin-bottom:4px">Daily Token Budget (blank = unlimited)</label>
            <input id="gov-tok-budget" type="number" class="input-dark" style="width:100%" value="${p.daily_token_budget != null ? esc(p.daily_token_budget) : ''}">
          </div>
        </div>
      </div>

      <div class="card">
        <div class="cp-card-head">
          <h3>🔍 Project Findings (${findings.length}) &amp; KPIs</h3>
          <div class="cp-inline-controls">
            <button class="btn btn-xs btn-primary" id="gov-obs-btn">🔍 Run Observe</button>
          </div>
        </div>
        <div style="display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;margin-bottom:10px;font-size:11.5px">
          <div style="padding:8px 10px;border:1px solid var(--border);border-radius:6px;background:var(--bg);display:flex;flex-direction:column;gap:3px">
            <div style="color:var(--muted)">Verified Merged</div>
            <strong class="mono" style="font-size:14px;color:var(--text)">${ns.verified_merged_features || 0}</strong>
          </div>
          <div style="padding:8px 10px;border:1px solid var(--border);border-radius:6px;background:var(--bg);display:flex;flex-direction:column;gap:3px">
            <div style="color:var(--muted)">Cost / Feature</div>
            <strong class="mono" style="font-size:14px;color:var(--text)">${ns.cost_per_verified_feature_usd != null ? '$' + ns.cost_per_verified_feature_usd.toFixed(4) : '—'}</strong>
          </div>
          <div style="padding:8px 10px;border:1px solid var(--border);border-radius:6px;background:var(--bg);display:flex;flex-direction:column;gap:3px">
            <div style="color:var(--muted)">Time to Verified</div>
            <strong class="mono" style="font-size:14px;color:var(--text)">${ns.time_to_verified_output_seconds != null ? ns.time_to_verified_output_seconds.toFixed(1) + 's' : '—'}</strong>
          </div>
        </div>
        <div style="max-height:300px;overflow:auto;display:flex;flex-direction:column;gap:6px">
          ${findings.map((f) => `
            <div class="cp-finding-row" style="padding:7px 9px;font-size:11.5px">
              <div class="cp-finding-top">
                <div class="cp-finding-title">${pill(f.severity, f.severity === 'high' || f.severity === 'critical' ? 'var(--red)' : 'var(--yellow)')} <strong>${esc(f.category)}</strong> ${f.feature_id ? '<span>· ' + esc(f.feature_id) + '</span>' : ''}</div>
                <span class="cp-finding-meta mono">×${f.occurrence_count} · ${esc(f.status)}</span>
              </div>
            </div>
          `).join('') || '<div style="color:var(--muted);font-size:12px">Không có Finding nào.</div>'}
        </div>
      </div>
    </div>
  `;

  container.querySelector('#gov-save-btn')?.addEventListener('click', async () => {
    const tokRaw = container.querySelector('#gov-tok-budget')?.value.trim();
    const patch = {
      autonomy_observe: container.querySelector('#gov-obs')?.checked ? 1 : 0,
      autonomy_diagnose: container.querySelector('#gov-diag')?.checked ? 1 : 0,
      autonomy_repair: container.querySelector('#gov-rep')?.checked ? 1 : 0,
      autonomy_integrate: container.querySelector('#gov-int')?.checked ? 1 : 0,
      approval_mode: container.querySelector('#gov-appr-mode')?.value,
      default_adapter: container.querySelector('#gov-def-adapter')?.value,
      max_auto_merge_files: Number(container.querySelector('#gov-max-files')?.value || 5),
      max_auto_merge_lines: Number(container.querySelector('#gov-max-lines')?.value || 250),
      max_repair_attempts: Number(container.querySelector('#gov-max-att')?.value || 3),
      daily_token_budget: tokRaw ? Number(tokRaw) : null,
    };
    const { data } = await cpApi(`/api/projects/${encodeURIComponent(projectSlug)}/policy`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    });
    if (typeof window.toast === 'function') {
      window.toast(data?.ok ? `✅ Saved policy for ${projectSlug}` : `❌ ${data?.error}`, data?.ok ? 'var(--green)' : 'var(--red)');
    }
  });

  container.querySelector('#gov-obs-btn')?.addEventListener('click', async () => {
    const { data } = await cpApi(`/api/projects/${encodeURIComponent(projectSlug)}/observe`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ trigger_source: 'manual' }),
    });
    if (typeof window.toast === 'function') {
      window.toast(data?.ok ? `🔍 Observed: ${data.findings_created} new, ${data.findings_deduplicated} dedup` : `❌ ${data?.error}`);
    }
    mountProjectGovernanceTab(projectSlug);
  });
}

window.sfControlPlanePages = {
  renderDashboardControlPlaneStrip,
  loadControlPlanePage,
  loadAgentChatPage,
  mountProjectChatTab,
  mountProjectGovernanceTab,
  stopControlPlaneLiveTimers,
};

// Auto-hydrate initial view once ES module loads (avoids race with inline initApp)
renderDashboardControlPlaneStrip();
if (document.getElementById('page-control-plane')?.classList.contains('active')) {
  loadControlPlanePage();
}
if (document.getElementById('page-dashboard')?.classList.contains('active')) {
  const cm = window.location.pathname.match(/^\/agent-chat\/([^/]+)\/?$/);
  loadAgentChatPage(cm ? safeDecode(cm[1]) : null);
}
const curProjSel = document.getElementById('pw-project-select')?.value;
if (curProjSel && document.getElementById('pw-view-chat')?.classList.contains('active')) {
  mountProjectChatTab(curProjSel);
}
if (curProjSel && document.getElementById('pw-view-governance')?.classList.contains('active')) {
  mountProjectGovernanceTab(curProjSel);
}
