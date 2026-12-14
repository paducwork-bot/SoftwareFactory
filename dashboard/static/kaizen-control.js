// Phase 10: Zero-Human Autonomous Kaizen Factory UI (ES Module, Zero-Build)
// Renders Global Meta-Director Kill-Switch, Daily Energy Budget, 3D Space/Time/Energy
// Frontier Scorecard, Top-ROI Opportunities Queue, and Autonomous Cycle Audit Trail.

import { apiJson as kzApi } from './api-json.js?v=1';

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function kzPill(label, tone = '') {
  return `<span class="kz-pill ${tone}">${esc(label)}</span>`;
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
  if (v >= 1e6) return (v / 1e6).toFixed(2) + 'M';
  if (v >= 1e3) return (v / 1e3).toFixed(1) + 'K';
  return String(v);
}

function axisBadge(axis) {
  const map = {
    space: { label: 'Space', tone: 'is-cyan' },
    time: { label: 'Time', tone: 'is-warn' },
    energy: { label: 'Energy', tone: 'is-ok' },
  };
  const m = map[String(axis || '').toLowerCase()] || { label: axis || '3D', tone: '' };
  return kzPill(m.label, m.tone);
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
    NEEDS_REVISION: { label: '↻ Needs Revision', tone: 'is-warn' },
    BASELINE_FAILED: { label: '⚠ Baseline Failed', tone: 'is-warn' },
    INFRA_ERROR: { label: '⚡ Infra Error', tone: 'is-warn' },
    GATEWAY_UNAVAILABLE: { label: '🔌 Gateway Unavail', tone: 'is-warn' },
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
  cycleFilter: 'all',
  openFolds: { goal: false, frontier: false, scout: false },
  busy: false,
  onMutated: null,
  pollTimer: null,
  refresh: null,
  detail: null,
  repoInput: '',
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
  modal.style.cssText = 'position:fixed;inset:0;z-index:9999;background:rgba(0,0,0,0.72);display:flex;align-items:center;justify-content:center;padding:18px';
  modal.innerHTML = `
    <div style="background:var(--card, #111827);border:1px solid var(--border);border-radius:10px;max-width:860px;width:100%;max-height:86vh;display:flex;flex-direction:column;overflow:hidden;box-shadow:0 20px 50px rgba(0,0,0,0.5)">
      <div style="padding:12px 16px;border-bottom:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          ${cycleBadge(cycle.status, cycle.outcome_class)}
          ${axisBadge(cycle.axis)}
          <span class="mono" style="font-size:12px;font-weight:700">${esc(cycle.id)}</span>
          <span class="mono" style="font-size:11px;color:var(--green)">${fmtTokens(cTok)} tok${Number(cycle.cached_input_tokens || 0) > 0 ? ` (bill ${fmtTokens(cycle.billable_tokens || cTok)} · cache ${fmtTokens(cycle.cached_input_tokens)})` : ''}</span>
          ${cycle.duration_ms ? `<span class="mono" style="font-size:11px;color:var(--muted)">${Math.round(Number(cycle.duration_ms) / 1000)}s</span>` : ''}
          ${cv.rounds_completed ? pill(`💬 ${cv.rounds_completed} vòng phản biện`, 'var(--cyan)') : ''}
          ${cycle.checkpoint_path ? pill('💾 Checkpoint saved', 'var(--yellow)') : ''}
          ${cycle.resumed_from_cycle_id ? pill(`↩ Resumed ${String(cycle.resumed_from_cycle_id).slice(-7)}`, 'var(--cyan)') : ''}
        </div>
        <div style="display:flex;align-items:center;gap:6px">
          ${awaitingMerge ? `<button class="btn btn-xs" id="kz-modal-reject-branch-btn" style="color:var(--red);border-color:rgba(241,91,88,.45)">Bỏ nhánh này</button>` : ''}
          <button class="btn btn-xs" id="kz-modal-close-btn">✕ Đóng</button>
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
            <div style="font-size:11.5px;font-weight:700;color:var(--accent);margin-bottom:8px">💬 DIỄN BIẾN PHẢN BIỆN & CHỈNH SỬA QUA LẠI (${transcript.length} lượt)</div>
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
                    ${turn.test_tail ? `<pre class="mono" style="margin:6px 0 0;padding:6px;background:rgba(0,0,0,0.35);border-radius:4px;font-size:10.5px;overflow:auto;max-height:140px;white-space:pre-wrap">${esc(turn.test_tail)}</pre>` : ''}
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
  const close = () => modal.remove();
  modal.addEventListener('click', (ev) => {
    if (ev.target === modal) close();
  });
  modal.querySelector('#kz-modal-close-btn')?.addEventListener('click', close);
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
  if (r === 'target_paths_dirty_in_live_repo') return 'chờ commit file đang sửa trên main';
  if (r === 'baseline_fix_in_progress') return 'đang xử lý tác vụ sửa lỗi nền duy nhất';
  if (r === 'baseline_failed_awaiting_manual_fix') return 'tạm dừng do lỗi kiểm thử nền (cần xử lý lỗi nền trước)';
  if (r === 'draining_for_auto_deploy' || r === 'draining_for_coordinated_deploy') return 'đang hẹn các bên chốt lượt để cùng Deploy';
  if (r.startsWith('parallel_dispatched')) return r.replace('parallel_dispatched', 'đã kích hoạt song song');
  return r;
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
      const [state, project, scout] = await Promise.all([
        kzApi('/api/kaizen/status', { signal }),
        kzApi('/api/kaizen/projects/factory', { signal }),
        kzApi('/api/kaizen/scout/status', { signal }),
      ]);
      data = { ...state.data, project: project.data, scout: scout.data };
    }
    if (signal.aborted || !root.isConnected || kzState.busy) return;
    if (!data?.ok) throw new Error(data?.error || 'Không lấy được trạng thái Director');
    kzState.statusData = data;
    kzState.scoutData = data.scout;
    kzState.projectData = data.project;
    renderKaizenPanel();
  } catch (err) {
    if (!signal.aborted && root.isConnected) {
      root.innerHTML = `<div class="card" style="margin-bottom:12px;color:var(--red)">Kaizen UI error: ${esc(err.message)}</div>`;
    }
  } finally {
    if (kzState.refresh === controller) kzState.refresh = null;
  }
}

function renderKaizenPanel() {
  const el = kzState.rootEl;
  if (!el || !kzState.statusData) return;
  const scrollOffsets = Array.from(el.querySelectorAll('.kz-scroll-list'), list => list.scrollTop);
  const dir = kzState.statusData.director || {};
  const pdata = kzState.projectData || {};
  const prof = pdata.profile || {};
  const snap = pdata.frontier_snapshot || null;
  const opps = Array.isArray(pdata.opportunities) ? pdata.opportunities : [];
  // The server orders the active batch by phase, retry tier and ROI.
  const activeOpps = opps.filter(o => ['running', 'open'].includes(o.status));
  const cycles = Array.isArray(pdata.cycles) ? pdata.cycles : [];
  const successfulCycles = Array.isArray(pdata.successful_cycles)
    ? pdata.successful_cycles
    : cycles.filter((c) => c.status === 'exported' || c.status === 'merged');
  const statusCounts = pdata.cycle_status_counts || {};
  const outcomeCounts = pdata.cycle_outcome_counts || kzState.statusData.outcome_counts || {};
  const hasOutcomeCounts = Object.values(outcomeCounts).some((v) => Number(v || 0) > 0);
  const countMerged = hasOutcomeCounts ? Number(outcomeCounts.MERGED || 0) : Number(statusCounts.merged || 0);
  const countVerified = hasOutcomeCounts ? Number(outcomeCounts.VERIFIED || 0) : Number(statusCounts.exported || 0);
  const countSuccess = (countMerged + countVerified) || successfulCycles.length;
  const countRunning = hasOutcomeCounts
    ? Number(outcomeCounts.RUNNING || 0)
    : Number(statusCounts.running || cycles.filter((c) => c.status === 'running').length);
  const countTrueRejected = hasOutcomeCounts
    ? Number((outcomeCounts.REJECTED || 0) + (outcomeCounts.ROLLED_BACK || 0))
    : Number((statusCounts.discarded || 0) + (statusCounts.rolled_back || 0));
  const countNeedsRevision = hasOutcomeCounts ? Number(outcomeCounts.NEEDS_REVISION || 0) : 0;
  const countInfraOrGateway = hasOutcomeCounts
    ? Number((outcomeCounts.INFRA_ERROR || 0) + (outcomeCounts.GATEWAY_UNAVAILABLE || 0) + (outcomeCounts.BASELINE_FAILED || 0))
    : Number(statusCounts.failed || 0);
  const countDeferredOnly = hasOutcomeCounts ? Number(outcomeCounts.DEFERRED || 0) : Number(statusCounts.deferred || 0);
  const countInfraTab = countInfraOrGateway + countDeferredOnly;
  const countCancelled = hasOutcomeCounts ? Number(outcomeCounts.CANCELLED || 0) : 0;
  const directResolvedCnt = Number(pdata.direct_resolved_count ?? kzState.statusData.direct_resolved_count ?? 0);
  const baselineHealth = pdata.baseline_health || kzState.statusData.baseline_health || {};
  const baselineFailed = String(baselineHealth.status || '').toLowerCase() === 'failed';
  const filteredCycles = (() => {
    if (kzState.cycleFilter === 'success') return successfulCycles;
    if (kzState.cycleFilter === 'running') return cycles.filter((c) => resolveOutcomeClass(c) === 'RUNNING');
    if (kzState.cycleFilter === 'needs_revision') return cycles.filter((c) => resolveOutcomeClass(c) === 'NEEDS_REVISION');
    if (kzState.cycleFilter === 'rejected' || kzState.cycleFilter === 'discarded') {
      return cycles.filter((c) => ['REJECTED', 'ROLLED_BACK'].includes(resolveOutcomeClass(c)));
    }
    if (kzState.cycleFilter === 'infra' || kzState.cycleFilter === 'retryable' || kzState.cycleFilter === 'deferred') {
      return cycles.filter((c) => ['INFRA_ERROR', 'GATEWAY_UNAVAILABLE', 'BASELINE_FAILED', 'DEFERRED'].includes(resolveOutcomeClass(c)));
    }
    if (kzState.cycleFilter === 'cancelled') return cycles.filter((c) => resolveOutcomeClass(c) === 'CANCELLED');
    return cycles;
  })();
  const cycleById = new Map([...cycles, ...successfulCycles].map((c) => [String(c.id || ''), c]));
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
  const majorCriticGw = routing.major_critic_gateway || '';
  const majorCriticModel = routing.major_critic_model || '';
  const hasAstraMajor = Boolean(routing.has_astra_major_critic && majorCriticModel);
  const criticFailover = kzState.statusData.critic_failover || {};
  const criticFailoverActive = Boolean(criticFailover.active);
  const codexResetLabel = criticFailover.resets_at ? fmtShortTime(criticFailover.resets_at) : (criticFailover.cooldown_until ? fmtShortTime(criticFailover.cooldown_until) : '');
  const codexQuotaNote = criticFailover.primary_used_pct != null
    ? `Codex 5h ${Math.round(Number(criticFailover.primary_used_pct))}%${criticFailover.secondary_used_pct != null ? ` (tuần ${Math.round(Number(criticFailover.secondary_used_pct))}%)` : ''}${codexResetLabel ? ` · hồi ${codexResetLabel}` : ''}`
    : `${criticFailover.primary_gateway || 'codex_local'} hết quota${codexResetLabel ? ` · hồi ${codexResetLabel}` : ''}`;
  const gov = kzState.statusData.governor || {};
  const minRamMb = Number(kzState.statusData.min_free_ram_mb || 4096);
  const availRamMb = gov.ram_available_mb != null ? Number(gov.ram_available_mb) : null;
  const ramOk = gov.ram_pressure_level !== 'critical' && availRamMb != null && availRamMb > minRamMb;
  const liveCycles = Array.isArray(kzState.statusData.live_cycles) ? kzState.statusData.live_cycles : [];
  const liveById = new Map(liveCycles.map((lc) => [String(lc.id || ''), lc]));
  const maxParallel = Number(kzState.statusData.max_parallel_cycles || dir.max_parallel_cycles || 4);
  const activeParallel = Math.max(Number(kzState.statusData.active_parallel_cycles || 0), liveCycles.length);
  const tokTel = kzState.statusData.token_telemetry || {};
  const tickSummary = dir.last_tick_summary || {};
  const tickResults = Array.isArray(tickSummary.results) ? tickSummary.results : [];
  const lastManual = kzState.statusData.last_manual_dispatch || null;

  const tokCapRaw = Number(dir.daily_token_cap ?? 0);
  const tokUnlimited = Boolean(dir.token_limit_unlimited) || tokCapRaw <= 0;
  const tokCompletedToday = Number(tokTel.tokens_used_today ?? dir.tokens_used_today ?? 0);
  const tokInFlight = Number(tokTel.tokens_in_flight || 0);
  const tokTodayEff = Number(tokTel.effective_tokens_today ?? (tokCompletedToday + tokInFlight));
  const tok24h = Number(tokTel.tokens_last_24h ?? tokTodayEff);
  const tokBillableAll = Number(tokTel.billable_tokens_all_time ?? tokTel.tokens_all_time ?? tokTodayEff);
  const tokCachedAll = Number(tokTel.cached_input_tokens_all_time || 0);
  const tokCacheHitPct = Number(tokTel.cache_hit_rate_pct || 0);
  const tokAllTime = Number(tokTel.tokens_all_time ?? tokTodayEff);
  const tokAvgCycle = Number(tokTel.avg_tokens_per_cycle || 0);
  const recentTokList = Array.isArray(tokTel.recent_cycle_tokens) ? tokTel.recent_cycle_tokens : [];
  const maxRecentTok = Math.max(1, ...recentTokList.map((x) => Number(x.tokens_used || 0)));
  const cycCapRaw = Number(dir.max_cycles_per_day ?? 0);
  const cycUnlimited = Boolean(dir.cycle_limit_unlimited) || cycCapRaw <= 0;
  const missionGoal = String(dir.mission_goal || 'Ưu tiên 24/7 tối ưu chính SoftwareFactory trước: tổng hợp tín hiệu từ nhiều session chat/planning, human feedback, lỗi thực tế và luồng làm lại website theo link để chuẩn hóa mọi luồng build app web, check lỗi và tự tối ưu.');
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
  const kaizenAheadCnt = Number(gitSync.kaizen_ahead_count || 0);
  const hasOrigin = Boolean(gitSync.has_origin);
  const dirtyCnt = Number(gitSync.dirty_count || 0);
  const kaizenBranchLabel = String(gitSync.kaizen_branch || 'kaizen/live');
  const canBatchMergeMain = Boolean(pendingExportedCnt > 0 || (hasOrigin && mainAheadCnt > 0));
  const lastDep = deployCoord.last_deployed || autoDeploy.last_deploy || null;
  const lastPush = lastDep?.git_push || null;
  const showSyncBox = Boolean(
    successfulCycles.length || pendingExportedCnt > 0 || conflictExportedCnt > 0 || mainAheadCnt > 0 || kaizenAheadCnt > 0 || deployCoord.active
  );
  const backlogStatus = kzState.statusData.backlog_status || {};

  el.innerHTML = `
    <div class="card kz-card ${dir.enabled ? 'is-active-loop' : ''}">
      <div class="kz-head">
        <div class="kz-head-left">
          <h3 class="kz-title">Autonomous Kaizen</h3>
          ${dir.enabled ? kzPill('● Active 24/7', 'is-ok') : kzPill('Paused', 'is-warn')}
          ${kzPill(`${activeParallel}/${maxParallel} slots`, activeParallel > 0 ? 'is-cyan' : '')}
          ${prof.merge_policy === 'auto_merge_main' ? kzPill('Auto Deploy + Push kaizen', 'is-ok') : ''}
          ${backlogStatus.phase === 'meta_kaizen' ? kzPill(`1 · Tự tối ưu Director (${backlogStatus.phase_remaining})`, 'is-cyan') : ''}
          ${backlogStatus.phase === 'factory' ? kzPill(`2 · Tối ưu Factory (${backlogStatus.phase_remaining})`, 'is-accent') : ''}
          ${backlogStatus.backlog_drain_mode ? kzPill(`🔁 Chạy lại lỗi/tạm dừng: ${backlogStatus.deferred_count || 0} hold · ${backlogStatus.failed_count || 0} fail`, 'is-warn') : ''}
          ${baselineFailed ? kzPill(`⚠ Baseline Failed (${String(baselineHealth.failure_signature || 'verify').slice(0, 28)})`, 'is-err') : ''}
          ${pendingDeploy ? kzPill(`🚦 Lượt nghỉ (${deploySyncTarget === 'main' ? 'Merge + Push main' : 'Deploy + Push kaizen'})${deployWaiting.length ? ` · chờ ${deployWaiting.join(', ')}` : ''}`, 'is-cyan') : ''}
          ${criticFailoverActive ? kzPill(`Fallback: ${criticFailover.fallback_model || criticFailover.fallback_gateway}`, 'is-warn') : ''}
          ${pendingExportedCnt > 0 ? kzPill(`${pendingExportedCnt} chờ gộp`, 'is-warn') : ''}
          ${conflictExportedCnt > 0 ? kzPill(`⚠ ${conflictExportedCnt} xung đột`, 'is-err') : ''}
        </div>
        <div class="cp-inline-controls">
          <select id="kz-parallel-select" class="input-dark" style="min-width:104px" title="Số vòng tối ưu chạy song song đồng thời">
            ${[1, 2, 3, 4, 5, 6].map((n) => `<option value="${n}" ${n === maxParallel ? 'selected' : ''}>${n} luồng</option>`).join('')}
          </select>
          <button class="btn btn-xs" id="kz-self-audit-btn" ${kzState.busy ? 'disabled' : ''} title="Chạy Multi-Agent Self-Audit từ sessions, feedback, lỗi &amp; missions">
            Self-Audit
          </button>
          <button class="btn btn-xs ${dir.enabled ? '' : 'btn-primary'}" id="kz-toggle-director-btn" style="${dir.enabled ? 'border-color:rgba(241,91,88,.45);color:var(--red)' : ''}">
            ${dir.enabled ? 'Pause' : 'Activate 24/7'}
          </button>
        </div>
      </div>

      <!-- Compact 4-Column Responsive Telemetry Strip -->
      <div class="kz-kpi-grid">
        <div class="kz-kpi-tile">
          <div class="kz-kpi-k">
            <span>Tokens hôm nay</span>
            <span class="mono" style="color:var(--green)">${tokUnlimited ? '∞' : fmtTokens(tokCapRaw)}</span>
          </div>
          <div class="kz-kpi-v mono">
            ${fmtTokens(tokTodayEff)}
            ${tokInFlight > 0 ? `<span style="font-size:11px;color:var(--cyan);font-weight:500"> +${fmtTokens(tokInFlight)}</span>` : ''}
          </div>
          <div class="kz-kpi-sub mono">24h ${fmtTokens(tok24h)}${tokCachedAll > 0 ? ` · Cache ${tokCacheHitPct.toFixed(0)}%` : ''} · TB ${fmtTokens(tokAvgCycle)}/vòng</div>
        </div>

        <div class="kz-kpi-tile">
          <div class="kz-kpi-k">
            <span>Cycles</span>
            <span class="mono">${dir.cycles_today || 0}/${cycUnlimited ? '∞' : cycCapRaw}</span>
          </div>
          <div class="kz-kpi-v mono">
            <span style="color:var(--green)">${countMerged}</span> merged${countVerified > 0 ? ` <span style="font-size:11px;color:var(--cyan)">· ${countVerified} verified</span>` : ''}${directResolvedCnt > 0 ? ` <span style="font-size:11px;color:var(--muted)">(+${directResolvedCnt} direct)</span>` : ''}
          </div>
          <div class="kz-kpi-sub mono">Rejected ${countTrueRejected} · Revise ${countNeedsRevision} · Infra ${countInfraOrGateway}</div>
        </div>

        <div class="kz-kpi-tile">
          <div class="kz-kpi-k">
            <span>3D Frontier</span>
            <span class="mono">${snap?.git_sha ? esc(snap.git_sha.slice(0, 7)) : '—'}</span>
          </div>
          <div class="kz-kpi-v mono" style="color:var(--accent)">
            ${snap ? Number(snap.composite_score || 100).toFixed(1) : '—'}
          </div>
          <div class="kz-kpi-sub mono">S:${snap ? Number(snap.space_score).toFixed(0) : '—'} · T:${snap ? Number(snap.time_score).toFixed(0) : '—'} · E:${snap ? Number(snap.energy_score).toFixed(0) : '—'}</div>
        </div>

        <div class="kz-kpi-tile ${criticFailoverActive ? 'is-warn' : ''}">
          <div class="kz-kpi-k">
            <span>Routing</span>
            <span class="mono" style="color:var(--muted)">kaizen auto · main 1-click</span>
          </div>
          <div class="kz-kpi-v mono" style="font-size:12.5px">${esc(execGw)}</div>
          <div class="kz-kpi-sub mono" title="${esc(criticFailoverActive ? `${codexQuotaNote} → ${criticFailover.fallback_model || criticFailover.fallback_gateway}` : (hasAstraMajor ? `Major Critic: ${majorCriticModel}` : extCritics.join(', ')))}">
            ${criticFailoverActive
              ? `Fallback: ${esc(criticFailover.fallback_model || criticFailover.fallback_gateway)}`
              : (hasAstraMajor ? `Critic: ${esc(majorCriticModel)}` : `Critics: ${esc(extCritics.length ? extCritics.join(', ') : 'Auto')}`)}
          </div>
        </div>
      </div>

      <!-- Quiet Live Heartbeat & Active Workers Bar -->
      <div class="kz-status-bar ${liveCycles.length ? 'is-live' : ''}">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          ${kzPill(`RAM ${fmtRamGb(availRamMb)}`, ramOk ? 'is-ok' : 'is-err')}
          <span class="mono" style="color:var(--muted);font-size:11px">Tick: ${esc(fmtShortTime(dir.last_tick_at))}</span>
        </div>
        <div class="mono" style="color:var(--muted);font-size:11px;max-width:100%;overflow:hidden;text-overflow:ellipsis">
          ${tickResults.length
            ? tickResults.slice(0, 2).map((r) => `${r.project_slug}: ${r.error ? 'err: ' + r.error : (r.spawned ? `+${r.spawned} (${r.active_parallel || liveCycles.length}/${r.max_parallel || maxParallel})` : (r.deferred ? fmtTickReason(r.reason) : (r.merged ? 'merged' : fmtTickReason(r.reason))))}`).join(' · ')
            : (dir.enabled ? 'Chờ heartbeat kế tiếp...' : `Paused: ${dir.paused_reason || 'manual'}`)}
          ${lastManual && (lastManual.deferred || lastManual.status === 'error')
            ? ` · ${fmtTickReason(lastManual.reason)}`
            : ''}
        </div>
        ${liveCycles.length ? `
          <div style="width:100%;display:flex;flex-direction:column;gap:5px;padding-top:7px;border-top:1px solid var(--border)">
            ${liveCycles.map((lc, idx) => {
              const exactTok = Number(lc.tokens_used || 0);
              const estTok = Number(lc.estimated_stream_tokens || 0);
              const dispTok = Math.max(exactTok, estTok);
              const tokLabel = dispTok > 0 ? `${exactTok >= estTok ? '' : '~'}${fmtTokens(dispTok)} tok` : '...';
              return `
                <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;font-size:11.5px">
                  <div style="display:flex;align-items:center;gap:6px;min-width:0;flex:1">
                    ${kzPill(`#${idx + 1}`, 'is-accent')}
                    ${axisBadge(lc.planning_phase || 'energy')}
                    <span class="mono" style="color:var(--text);font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(lc.prompt_preview || '')}">${esc(lc.prompt_preview || lc.project_slug)}</span>
                  </div>
                  <div class="mono" style="display:flex;align-items:center;gap:8px;white-space:nowrap;font-size:11px;color:var(--muted)">
                    <span style="color:var(--green)">${esc(tokLabel)}</span>
                    <span>${Math.round((lc.elapsed_ms || 0) / 1000)}s</span>
                  </div>
                </div>
              `;
            }).join('')}
          </div>
        ` : ''}
      </div>

      ${baselineFailed ? `
        <div class="kz-item" style="margin-bottom:10px;border-color:rgba(241,91,88,.45);background:rgba(241,91,88,.07)">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
            <strong style="font-size:12px;color:var(--red)">⚠ Lỗi kiểm thử nền (BASELINE_FAILED) — Đã tạm dừng các tác vụ khác</strong>
            <span class="mono" style="font-size:10.5px;color:var(--muted)">${esc(baselineHealth.failure_signature || '')}${baselineHealth.affected_cycles_count ? ` · chặn ${baselineHealth.affected_cycles_count} lượt` : ''}</span>
          </div>
          <div class="mono" style="font-size:11px;color:var(--text);margin-top:4px">${esc(baselineHealth.error_summary || 'Kiểm thử nền thất bại trước khi sửa code.')}</div>
          ${baselineHealth.fix_opportunity_id ? `<div class="mono" style="font-size:10.5px;color:var(--cyan);margin-top:3px">Đang gom vào duy nhất 1 tác vụ sửa lỗi nền: ${esc(baselineHealth.fix_opportunity_id)}</div>` : ''}
        </div>
      ` : ''}

      <!-- Synchronized Batch Merge, Rest-Round Deploy & GitHub Push Box -->
      ${showSyncBox ? `
        <div class="kz-approvals-box">
          <div class="kz-col-head" style="margin-bottom:6px">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              <span class="kz-col-title" style="color:var(--green)">Tối ưu thành công &amp; đồng bộ GitHub (${countSuccess})</span>
              ${hasOrigin ? (
                kaizenAheadCnt === 0 && gitSync.kaizen_remote_exists
                  ? kzPill(`${kaizenBranchLabel} ✓`, 'is-ok')
                  : kzPill(`${kaizenBranchLabel} +${Math.max(1, kaizenAheadCnt)}`, 'is-cyan')
              ) : ''}
              ${hasOrigin || pendingExportedCnt > 0 ? (
                !canBatchMergeMain && gitSync.main_remote_exists
                  ? kzPill('main ✓', 'is-ok')
                  : kzPill(
                      `main: ${[
                        pendingExportedCnt > 0 ? `${pendingExportedCnt} nhánh` : '',
                        mainAheadCnt > 0 ? `+${mainAheadCnt} commit` : '',
                      ].filter(Boolean).join(' · ') || 'chờ sync'}`,
                      'is-warn'
                    )
              ) : ''}
            </div>
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              <span class="mono" style="font-size:10.5px;color:var(--muted)">Merged: ${Number(statusCounts.merged || 0)} · Chờ gộp: ${pendingExportedCnt}${conflictExportedCnt > 0 ? ` · <span style="color:var(--red)">Xung đột: ${conflictExportedCnt}</span>` : ''}</span>
              ${(canBatchMergeMain || isDrainingMain) ? `
                <button
                  class="btn btn-xs btn-primary"
                  id="kz-sync-merge-main-btn"
                  ${(kzState.busy || isDrainingMain) ? 'disabled' : ''}
                  title="Mở lượt nghỉ đồng bộ: đợi các luồng đang chạy chốt xong → gộp tổng vào main → Deploy &amp; Push origin/main 1 lượt"
                >
                  ${isDrainingMain
                    ? 'Đang nghỉ đồng bộ main...'
                    : (pendingExportedCnt > 0
                      ? `Merge tổng → main (${pendingExportedCnt}${mainAheadCnt > 0 ? ` · +${mainAheadCnt}` : ''})`
                      : `Merge tổng &amp; Push → main (${mainAheadCnt})`)}
                </button>
              ` : ''}
            </div>
          </div>
          ${deployCoord.active ? `
            <div class="mono" style="font-size:11px;color:var(--cyan);margin-bottom:6px;padding:6px 8px;border:1px solid rgba(56,189,248,0.28);border-radius:6px;background:rgba(56,189,248,0.06)">
              🚦 Lượt nghỉ đồng bộ (${deploySyncTarget === 'main' ? 'Merge tổng → main · Deploy · Push GitHub' : 'Deploy · Push origin/kaizen'}) — ${deployWaiting.length ? `chờ ${esc(deployWaiting.join(', '))} chốt lượt` : 'tất cả đã nghỉ, đang đồng bộ...'}
            </div>
          ` : ''}
          ${dirtyCnt > 0 && pendingExportedCnt > 0 ? `
            <div class="mono" style="font-size:10.5px;color:var(--yellow);margin-bottom:6px">
              ⚠️ Repo đang có ${dirtyCnt} file chưa commit (${esc((gitSync.dirty_paths || []).slice(0, 3).join(', '))}) — cần commit/stash trước khi gộp nhánh vào main.
            </div>
          ` : ''}
          ${lastDep ? `
            <div class="mono" style="font-size:10.5px;color:var(--muted);margin-bottom:${successfulCycles.length ? '6px' : '0'}">
              Đồng bộ gần nhất: ${esc(String(lastDep.sha || '').slice(0, 7) || '—')} · ${esc(lastPush?.pushed_remote || (lastDep.sync_target === 'main' ? 'main' : 'kaizen'))} · ${esc(fmtShortTime(lastDep.deployed_at))}
              ${lastPush && lastPush.error ? ` · <span style="color:var(--red)">Push lỗi: ${esc(lastPush.error)}</span>` : ''}
            </div>
          ` : ''}
          ${successfulCycles.length ? `
            <div style="display:flex;flex-direction:column;gap:6px;max-height:200px;overflow-y:auto">
              ${successfulCycles.map((c) => {
                const isConflict = c.status === 'exported' && c.approval_status === 'merge_conflict';
                const awaitingMerge = c.status === 'exported' && c.exported_branch && !['approved_merged', 'rejected', 'merge_conflict', 'requeued_after_conflict'].includes(c.approval_status);
                const roundsDone = Number(c.rounds_completed ?? c.council_verdict?.rounds_completed ?? 0);
                return `
                  <div class="kz-item ${isConflict ? 'is-err' : (awaitingMerge ? 'is-awaiting' : 'is-merged')}" style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap${isConflict ? ';border-color:rgba(241,91,88,.45);background:rgba(241,91,88,.06)' : ''}">
                    <div style="min-width:0;flex:1">
                      <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                        ${isConflict ? kzPill('⚠ Conflict', 'is-err') : cycleBadge(c.status, c.outcome_class)} ${axisBadge(c.axis)}
                        ${roundsDone > 1 ? kzPill(`${roundsDone} vòng`, 'is-cyan') : ''}
                        <span class="mono" style="font-size:10.5px;color:var(--muted)">${fmtTokens(c.tokens_used)} tok</span>
                        ${c.pushed_remote ? kzPill(`↑ ${c.pushed_remote}`, c.pushed_remote === 'origin/main' ? 'is-ok' : 'is-cyan') : ''}
                        ${c.exported_branch ? `<span class="mono" style="font-size:10.5px;color:var(--cyan)">${esc(c.exported_branch)}</span>` : ''}
                        ${c.pr_url ? `<a href="${esc(c.pr_url)}" target="_blank" rel="noopener noreferrer" class="mono" style="font-size:10.5px;text-decoration:underline">PR ↗</a>` : ''}
                      </div>
                      <div style="font-size:11.5px;color:var(--text);margin-top:3px">${esc(c.summary || '—')}</div>
                    </div>
                    <div style="display:flex;gap:4px;align-items:center;flex-wrap:wrap">
                      ${isConflict ? `
                        <button class="btn btn-xs btn-primary kz-requeue-conflict-btn" data-cycle-id="${esc(c.id)}" ${kzState.busy ? 'disabled' : ''} title="Xóa nhánh cũ bị conflict và mở lại cơ hội chạy sạch trên HEAD mới">Chạy lại</button>
                        <button class="btn btn-xs kz-reject-conflict-btn" data-cycle-id="${esc(c.id)}" ${kzState.busy ? 'disabled' : ''} title="Bỏ qua nhánh bị conflict">Bỏ qua</button>
                      ` : ''}
                      <button class="btn btn-xs kz-view-cycle-btn" data-cycle-id="${esc(c.id)}">Chi tiết</button>
                    </div>
                  </div>
                `;
              }).join('')}
            </div>
          ` : ''}
        </div>
      ` : ''}

      <!-- Primary Workspace: Top-ROI Queue & Recent Cycles -->
      <div class="kz-split-grid">
        <div>
          <div class="kz-col-head">
            <span class="kz-col-title">Auto-Queue (${activeOpps.length})</span>
          </div>
          <div class="kz-scroll-list">
            ${(() => {
              let openRank = 0;
              return activeOpps.map((o) => {
                const st = String(o.status || 'open').toLowerCase();
                let queuePill = kzPill('Running', 'is-accent');
                if (o.next_batch && st === 'open') {
                  queuePill = kzPill('Đợt sau');
                } else if (st === 'open' && backlogStatus.phase === 'meta_kaizen' && !o.meta_kaizen) {
                  queuePill = kzPill('Chờ Director');
                } else if (st === 'open') {
                  openRank += 1;
                  queuePill = kzPill(openRank === 1 ? 'Next #1' : `#${openRank}`, openRank === 1 ? 'is-ok' : '');
                }
                return `
                  <div class="kz-item ${st === 'running' ? 'is-running' : ''}" style="display:flex;justify-content:space-between;align-items:center;gap:8px">
                    <div style="min-width:0;flex:1">
                      <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                        ${axisBadge(o.axis)}
                        <strong style="font-size:12px;font-weight:600">${esc(o.title)}</strong>
                      </div>
                      <div class="mono" style="font-size:10.5px;color:var(--muted);margin-top:3px">
                        ROI ${Number(o.roi_score || 0).toFixed(1)} · +${Number(o.expected_gain_pct || 0).toFixed(1)}% · ~${fmtTokens(o.estimated_tokens)} tok
                        ${Array.isArray(o.target_paths) && o.target_paths.length ? ` · ${esc(o.target_paths[0])}${o.target_paths.length > 1 ? ` +${o.target_paths.length - 1}` : ''}` : ''}
                      </div>
                    </div>
                    ${queuePill}
                  </div>
                `;
              }).join('');
            })() || '<div style="font-size:12px;color:var(--muted);padding:6px 2px">Hàng đợi hiện trống.</div>'}
          </div>
        </div>

        <div>
          <div class="kz-col-head">
            <span class="kz-col-title">Recent Cycles (${filteredCycles.length}/${cycles.length})</span>
            <div style="display:flex;gap:4px;flex-wrap:wrap">
              ${[
                { k: 'all', label: `All (${cycles.length})` },
                { k: 'success', label: `Success (${countSuccess})` },
                { k: 'running', label: `Run (${countRunning})` },
                { k: 'needs_revision', label: `Revise (${countNeedsRevision})` },
                { k: 'infra', label: `Infra (${countInfraTab})` },
                { k: 'rejected', label: `Rejected (${countTrueRejected})` },
                ...(countCancelled > 0 ? [{ k: 'cancelled', label: `Cancel (${countCancelled})` }] : []),
              ].map((t) => `<button class="btn btn-xs kz-cycle-filter-btn ${kzState.cycleFilter === t.k ? 'btn-primary' : ''}" data-filter="${t.k}" style="padding:2px 7px;font-size:10.5px">${esc(t.label)}</button>`).join('')}
            </div>
          </div>
          <div class="kz-scroll-list">
            ${filteredCycles.map((c) => {
              const live = liveById.get(String(c.id || ''));
              const cTok = live
                ? Math.max(Number(c.tokens_used || 0), Number(live.tokens_used || 0), Number(live.estimated_stream_tokens || 0))
                : Number(c.tokens_used || 0);
              const isEstLive = Boolean(live && Number(live.estimated_stream_tokens || 0) > Number(live.tokens_used || 0));
              const cSummary = (c.status === 'running' && live?.stage)
                ? `${live.prompt_preview ? live.prompt_preview + ' — ' : ''}${live.stage}`
                : (c.summary || c.rollback_reason || '—');
              const roundsDone = Number(c.rounds_completed ?? c.council_verdict?.rounds_completed ?? 0);
              const hasDetail = Boolean(
                c.has_review || c.council_verdict?.pre_critique
                || (Array.isArray(c.council_verdict?.debate_transcript) && c.council_verdict.debate_transcript.length)
                || (Array.isArray(c.council_verdict?.votes) && c.council_verdict.votes.length)
                || (cSummary && cSummary.length > 140)
              );
              const isConflict = c.status === 'exported' && c.approval_status === 'merge_conflict';
              const awaitingMerge = c.status === 'exported' && c.exported_branch && !['approved_merged', 'rejected', 'merge_conflict', 'requeued_after_conflict'].includes(c.approval_status);
              const rowCls = isConflict ? 'is-err' : (awaitingMerge ? 'is-awaiting' : (c.status === 'merged' ? 'is-merged' : (c.status === 'running' ? 'is-running' : '')));
              return `
                <div class="kz-item ${rowCls}">
                  <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap">
                    <span style="display:flex;align-items:center;gap:5px;flex-wrap:wrap">
                      ${cycleBadge(c.status, c.outcome_class)} ${axisBadge(c.axis)}
                      ${roundsDone > 1 ? kzPill(`${roundsDone}v`, 'is-cyan') : ''}
                      ${c.checkpoint_path ? kzPill('💾 ckpt', 'is-warn') : ''}
                      ${c.resumed_from_cycle_id ? kzPill('↩ resumed', 'is-cyan') : ''}
                    </span>
                    <span style="display:flex;align-items:center;gap:6px">
                      <span class="mono" style="font-size:10.5px;color:var(--muted)">${isEstLive ? '~' : ''}${fmtTokens(cTok)} · ${c.merged_sha ? esc(c.merged_sha.slice(0, 7)) : esc(c.id.slice(-7))}</span>
                      ${hasDetail ? `<button class="btn btn-xs kz-view-cycle-btn" data-cycle-id="${esc(c.id)}" style="padding:1px 7px;font-size:10.5px">Chi tiết</button>` : ''}
                    </span>
                  </div>
                  <div style="font-size:11.5px;color:var(--muted);margin-top:4px;line-height:1.45;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden">${esc(cSummary)}</div>
                  ${awaitingMerge ? `
                    <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-top:6px;flex-wrap:wrap">
                      <span class="mono" style="font-size:10.5px;color:var(--cyan)">${esc(c.exported_branch)}</span>
                      <span class="mono" style="font-size:10.5px;color:var(--muted)">Đã gom — chờ Merge tổng</span>
                    </div>
                  ` : ''}
                </div>
              `;
            }).join('') || '<div style="font-size:12px;color:var(--muted);padding:6px 2px">Không có vòng nào trong bộ lọc này.</div>'}
          </div>
        </div>
      </div>

      <!-- Progressive Disclosure: 3D Frontier Breakdown & Strategic Goal -->
      <details class="kz-fold" data-kz-fold="frontier" ${kzState.openFolds?.frontier ? 'open' : ''}>
        <summary>
          <span>3D Frontier &amp; Tín hiệu nguồn (${Number(sigCounts.sessions_total || 0)} sessions · ${Number(sigCounts.open_findings_count || 0)} findings)</span>
          <span class="mono" style="font-size:11px;color:var(--muted)">Last Audit: ${esc(dir.last_self_audit_at ? fmtShortTime(dir.last_self_audit_at) : 'chưa chạy')} ▾</span>
        </summary>
        <div class="kz-fold-body">
          <div style="font-size:12px;color:var(--muted);margin-bottom:10px;line-height:1.5">${esc(missionGoal)}</div>
          <div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px">
            ${kzPill(`Sessions: ${Number(sigCounts.sessions_total || 0)} (${Number(sigCounts.factory_plans_count || 0)} plans)`, 'is-cyan')}
            ${kzPill(`Feedback: ${Number(sigCounts.human_feedback_count || 0) + Number(sigCounts.human_friction_count || 0)}`, 'is-accent')}
            ${kzPill(`Errors: ${Number(sigCounts.failed_runs_count || 0)} runs · ${Number(sigCounts.open_findings_count || 0)} findings`, Number(sigCounts.failed_runs_count || 0) > 0 ? 'is-warn' : '')}
            ${kzPill(`Missions: ${Number(sigCounts.website_missions_count || 0)}`, 'is-ok')}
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
          ` : '<div style="font-size:12px;color:var(--muted)">Chưa có 3D Baseline Snapshot.</div>'}
        </div>
      </details>

      <!-- Progressive Disclosure: Capability Slot Matrix & Knowledge Radar -->
      <details class="kz-fold" data-kz-fold="scout" ${kzState.openFolds?.scout ? 'open' : ''}>
        <summary>
          <span>Capability Slots (${slotMatrix.length}) · Watchlist (${scout.watchlist_count ?? watchlist.length}) · Knowledge Radar (${Number(knowledgeRadar.total_items || knowledgeItems.length || 0)})</span>
          <span class="mono" style="font-size:11px;color:var(--muted)">Mở rộng ▾</span>
        </summary>
        <div class="kz-fold-body">
          <div class="kz-scout-toolbar">
            <input id="kz-scout-repo-input" class="input-dark kz-scout-input" placeholder="owner/repo hoặc GitHub URL..." />
            <button class="btn btn-xs btn-primary" id="kz-scout-eval-btn" ${kzState.busy ? 'disabled' : ''}>Test &amp; So sánh</button>
            <button class="btn btn-xs" id="kz-scout-dry-btn" ${kzState.busy ? 'disabled' : ''}>Scout Dry-Run</button>
            <button class="btn btn-xs" id="kz-scout-run-btn" ${kzState.busy ? 'disabled' : ''}>Daily Scout</button>
            <button class="btn btn-xs" id="kz-knowledge-refresh-btn" ${kzState.busy ? 'disabled' : ''}>Refresh Radar</button>
            <button class="btn btn-xs" id="kz-scout-prune-btn" ${kzState.busy ? 'disabled' : ''}>Prune</button>
          </div>
          <div class="kz-scout-grid">
            <div style="display:flex;flex-direction:column;gap:5px;max-height:220px;overflow-y:auto">
              ${slotMatrix.map((s) => {
                const p = s.primary || {};
                const fb = (s.fallbacks || [])[0];
                return `
                  <div class="kz-item">
                    <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                      ${axisBadge(s.axis_focus)}
                      <strong class="mono" style="font-size:11px">${esc(s.slot_key)}</strong>
                      <span style="color:var(--green);font-weight:600;font-size:11.5px">→ ${esc(p.resource_id || 'empty')}</span>
                    </div>
                    <div class="mono" style="font-size:10.5px;color:var(--muted);margin-top:2px">
                      Arena ${Number(p.arena_score || 0).toFixed(1)} · ${p.execution_ms != null ? p.execution_ms + 'ms' : '—'} · ${Number(p.footprint_kb || 0).toFixed(0)}KB${fb ? ' · fb: ' + esc(fb.resource_id) : ''}
                    </div>
                  </div>
                `;
              }).join('') || '<div style="font-size:11.5px;color:var(--muted)">Chưa có Capability Slot nào.</div>'}
            </div>
            <div>
              <div class="kz-col-title" style="margin-bottom:5px">Idea Watchlist ${scoutRuns.length ? `· ${esc(scoutRuns[0].status)}` : ''}</div>
              <div style="display:flex;flex-direction:column;gap:5px;max-height:200px;overflow-y:auto">
                ${watchlist.slice(0, 8).map((w) => `
                  <div class="kz-item" style="font-size:11.5px">
                    <div style="display:flex;justify-content:space-between;gap:6px">
                      <a href="${esc(w.repo_url)}" target="_blank" rel="noopener noreferrer" class="mono" style="color:var(--cyan);font-weight:600">${esc(w.repo_full_name)}</a>
                      <span class="mono" style="color:var(--muted)">★ ${w.stars}</span>
                    </div>
                    <div style="color:var(--muted);margin-top:2px;font-size:11px">${esc(w.why_useful || '—')}</div>
                  </div>
                `).join('') || '<div style="font-size:11.5px;color:var(--muted)">Chưa có repo nào trong watchlist.</div>'}
              </div>
            </div>
          </div>
        </div>
      </details>
    </div>
  `;

  el.querySelectorAll('.kz-scroll-list').forEach((list, index) => {
    list.scrollTop = scrollOffsets[index] || 0;
  });
  const input = el.querySelector('#kz-scout-repo-input');
  if (input) {
    input.value = kzState.repoInput;
    input.addEventListener('input', () => { kzState.repoInput = input.value; });
  }

  el.querySelectorAll('details[data-kz-fold]').forEach((det) => {
    det.addEventListener('toggle', () => {
      const key = det.getAttribute('data-kz-fold');
      if (key && kzState.openFolds) kzState.openFolds[key] = det.open;
    });
  });

  el.querySelectorAll('.kz-cycle-filter-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      kzState.cycleFilter = btn.getAttribute('data-filter') || 'all';
      renderKaizenPanel();
    });
  });

  el.querySelectorAll('.kz-view-cycle-btn').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const cid = btn.getAttribute('data-cycle-id') || '';
      const cyc = cycleById.get(cid);
      if (!cyc) return;
      if (cyc.council_verdict) return openCycleDetailModal(cyc, liveById.get(cid));
      kzState.detail?.abort();
      const controller = new AbortController();
      kzState.detail = controller;
      btn.disabled = true;
      try {
        const { data } = await kzApi(`/api/kaizen/cycles/${encodeURIComponent(cid)}`, { signal: controller.signal });
        if (controller.signal.aborted || !el.isConnected) return;
        if (!data?.cycle) throw new Error(data?.error || 'Không tải được chi tiết chu kỳ');
        openCycleDetailModal(data.cycle, liveById.get(cid));
      } catch (err) {
        if (!controller.signal.aborted) window.toast?.(err.message);
      } finally {
        btn.disabled = false;
        if (kzState.detail === controller) kzState.detail = null;
      }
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
          const pushedLbl = gp.main_pushed
            ? ' & push origin/main'
            : (gp.kaizen_pushed ? ` & push ${gp.kaizen_remote || 'origin/kaizen/live'}` : '');
          window.toast(`✅ Đã đồng bộ tổng → main (${mergedCnt} nhánh gộp${pushedLbl}) — đang Deploy!`);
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
    btn.addEventListener('click', async () => {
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
    btn.addEventListener('click', async () => {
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

  el.querySelector('#kz-knowledge-refresh-btn')?.addEventListener('click', async () => {
    kzState.busy = true;
    renderKaizenPanel();
    try {
      const { data } = await kzApi('/api/kaizen/knowledge/refresh', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ limit_per_source: 8 }),
      });
      if (typeof window.toast === 'function') {
        window.toast(
          data?.ok
            ? `🌐 Đã cập nhật ${data.upserted || 0} tín hiệu tri thức mới (tổng ${data.total_items || 0})`
            : `❌ ${data?.error || 'Refresh failed'}`
        );
      }
    } finally {
      kzState.busy = false;
      await refreshKaizen();
    }
  });

  const runScout = async (dryRun) => {
    kzState.busy = true;
    renderKaizenPanel();
    try {
      const { data } = await kzApi('/api/kaizen/scout/run', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ dry_run: dryRun, max_arena_trials: dryRun ? 0 : 3 }),
      });
      const r = data?.run || {};
      if (typeof window.toast === 'function') {
        window.toast(
          data?.ok
            ? `🔎 GitHub Scout (${r.status}): ${r.direct_code_count || 0} Track A, ${r.watchlist_count || 0} Watchlist, ${r.arena_wins || 0} wins`
            : `⚠️ ${data?.error || r.error || 'Scout error'}`
        );
      }
    } finally {
      kzState.busy = false;
      await refreshKaizen();
    }
  };

  el.querySelector('#kz-scout-dry-btn')?.addEventListener('click', () => runScout(true));
  el.querySelector('#kz-scout-run-btn')?.addEventListener('click', () => runScout(false));

  el.querySelector('#kz-scout-eval-btn')?.addEventListener('click', async () => {
    const repoUrl = el.querySelector('#kz-scout-repo-input')?.value.trim();
    if (!repoUrl) return;
    kzState.busy = true;
    renderKaizenPanel();
    try {
      const { data } = await kzApi('/api/kaizen/scout/evaluate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ repo_url: repoUrl, run_arena: true }),
      });
      if (typeof window.toast === 'function') {
        const track = data?.candidate?.track || 'unknown';
        const verdict = data?.arena?.verdict || track;
        window.toast(data?.ok ? `⚔️ ${repoUrl}: track=${track}, verdict=${verdict}` : `❌ ${data?.error}`);
      }
    } finally {
      kzState.busy = false;
      await refreshKaizen();
    }
  });

  el.querySelector('#kz-scout-prune-btn')?.addEventListener('click', async () => {
    kzState.busy = true;
    renderKaizenPanel();
    try {
      const { data } = await kzApi('/api/kaizen/scout/prune', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      });
      if (typeof window.toast === 'function') {
        window.toast(
          data?.ok
            ? `🧹 Anti-Entropy: retired ${data.retired_overflow?.length || 0}, swept ${data.sandbox_clones_swept || 0} clones`
            : `❌ ${data?.error}`
        );
      }
    } finally {
      kzState.busy = false;
      await refreshKaizen();
    }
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
