// Phase 10: Zero-Human Autonomous Kaizen Factory UI (ES Module, Zero-Build)
// Renders Global Meta-Director Kill-Switch, Daily Energy Budget, 3D Space/Time/Energy
// Frontier Scorecard, Top-ROI Opportunities Queue, and Autonomous Cycle Audit Trail.

const CSRF_HEADER = { 'X-SF-Requested-With': 'SoftwareFactory' };

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

async function kzApi(url, opts = {}) {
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
  return `<span class="mono" style="display:inline-flex;align-items:center;padding:2px 8px;border-radius:10px;font-size:10.5px;line-height:1.35;white-space:nowrap;border:1px solid ${colorVar};color:${colorVar}">${esc(label)}</span>`;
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
    space: { label: 'SPACE · Dung lượng', color: 'var(--cyan)' },
    time: { label: 'TIME · Tốc độ', color: 'var(--yellow)' },
    energy: { label: 'ENERGY · Năng lượng', color: 'var(--green)' },
  };
  const m = map[String(axis || '').toLowerCase()] || { label: axis || '3D', color: 'var(--muted)' };
  return pill(m.label, m.color);
}

function cycleBadge(status) {
  const map = {
    merged: { label: '✓ MERGED → main', color: 'var(--green)' },
    exported: { label: '⎇ EXPORTED', color: 'var(--cyan)' },
    rolled_back: { label: '↩ AUTO-ROLLBACK', color: 'var(--red)' },
    discarded: { label: '✕ DISCARDED', color: 'var(--muted)' },
    running: { label: '● RUNNING', color: 'var(--accent)' },
    deferred: { label: '⏸ DEFERRED', color: 'var(--yellow)' },
    failed: { label: '✕ FAILED', color: 'var(--red)' },
  };
  const m = map[String(status || '').toLowerCase()] || { label: status || 'unknown', color: 'var(--muted)' };
  return pill(m.label, m.color);
}

const kzState = {
  rootEl: null,
  projects: [],
  selectedSlug: 'factory',
  statusData: null,
  projectData: null,
  scoutData: null,
  cycleFilter: 'all',
  busy: false,
  onMutated: null,
  pollTimer: null,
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

  const modal = document.createElement('div');
  modal.id = 'kz-cycle-detail-modal';
  modal.style.cssText = 'position:fixed;inset:0;z-index:9999;background:rgba(0,0,0,0.72);display:flex;align-items:center;justify-content:center;padding:18px';
  modal.innerHTML = `
    <div style="background:var(--card, #111827);border:1px solid var(--border);border-radius:10px;max-width:860px;width:100%;max-height:86vh;display:flex;flex-direction:column;overflow:hidden;box-shadow:0 20px 50px rgba(0,0,0,0.5)">
      <div style="padding:12px 16px;border-bottom:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          ${cycleBadge(cycle.status)}
          ${axisBadge(cycle.axis)}
          <span class="mono" style="font-size:12px;font-weight:700">${esc(cycle.id)}</span>
          <span class="mono" style="font-size:11px;color:var(--green)">${fmtTokens(cTok)} tok</span>
          ${cycle.duration_ms ? `<span class="mono" style="font-size:11px;color:var(--muted)">${Math.round(Number(cycle.duration_ms) / 1000)}s</span>` : ''}
          ${cv.rounds_completed ? pill(`💬 ${cv.rounds_completed} vòng phản biện`, 'var(--cyan)') : ''}
        </div>
        <button class="btn btn-xs" id="kz-modal-close-btn">✕ Đóng</button>
      </div>
      <div style="padding:14px 16px;overflow-y:auto;display:flex;flex-direction:column;gap:12px;font-size:12px">
        <div style="padding:10px 12px;border:1px solid var(--border);border-radius:8px;background:var(--bg)">
          <div style="font-size:11px;font-weight:700;color:var(--muted);margin-bottom:4px">TÓM TẮT KẾT QUẢ</div>
          <div style="white-space:pre-wrap;line-height:1.5;color:var(--text)">${esc(cycle.summary || cycle.rollback_reason || live?.stage || 'Đang chạy...')}</div>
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
  if (r === 'active_mission_in_progress') return 'nhường Mission cùng project';
  if (r === 'no_eligible_opportunity') return 'hết cơ hội open';
  if (r === 'lease_busy') return 'đang giữ lock project/slot';
  if (r === 'parallel_slots_full' || r === 'running_at_capacity') return 'đang chạy đủ luồng song song';
  if (r === 'running_active_cycles') return 'đang chạy các vòng hiện tại';
  if (r === 'target_paths_overlap_running') return 'chờ luồng khác nhả file trùng';
  if (r.startsWith('parallel_dispatched')) return r.replace('parallel_dispatched', 'đã kích hoạt song song');
  return r;
}

async function refreshKaizen() {
  if (!kzState.rootEl || !kzState.rootEl.isConnected) return;
  try {
    const [{ data: st }, { data: scout }] = await Promise.all([
      kzApi('/api/kaizen/status'),
      kzApi('/api/kaizen/scout/status'),
    ]);
    if (!st || !st.ok) {
      kzState.rootEl.innerHTML = `<div class="card" style="margin-bottom:12px;color:var(--muted)">Autonomous Kaizen chưa sẵn sàng: ${esc(st?.error || 'unknown')}</div>`;
      return;
    }
    kzState.statusData = st;
    kzState.scoutData = scout && scout.ok ? scout : null;
    kzState.selectedSlug = 'factory';

    const { data: pdata } = await kzApi('/api/kaizen/projects/factory');
    kzState.projectData = pdata && pdata.ok ? pdata : null;
    renderKaizenPanel();
  } catch (err) {
    if (kzState.rootEl) {
      kzState.rootEl.innerHTML = `<div class="card" style="margin-bottom:12px;color:var(--red)">Kaizen UI error: ${esc(err.message)}</div>`;
    }
  }
}

function renderKaizenPanel() {
  const el = kzState.rootEl;
  if (!el || !kzState.statusData) return;
  const dir = kzState.statusData.director || {};
  const pdata = kzState.projectData || {};
  const prof = pdata.profile || {};
  const snap = pdata.frontier_snapshot || null;
  const opps = Array.isArray(pdata.opportunities) ? pdata.opportunities : [];
  const activeOpps = opps
    .filter((o) => {
      const st = String(o.status || '').toLowerCase();
      return st === 'running' || st === 'open';
    })
    .sort((a, b) => {
      const aRun = String(a.status || '').toLowerCase() === 'running' ? 0 : 1;
      const bRun = String(b.status || '').toLowerCase() === 'running' ? 0 : 1;
      if (aRun !== bRun) return aRun - bRun;
      return Number(b.roi_score || 0) - Number(a.roi_score || 0);
    });
  const cycles = Array.isArray(pdata.cycles) ? pdata.cycles : [];
  const successfulCycles = Array.isArray(pdata.successful_cycles)
    ? pdata.successful_cycles
    : cycles.filter((c) => c.status === 'exported' || c.status === 'merged');
  const statusCounts = pdata.cycle_status_counts || {};
  const countSuccess = Number((statusCounts.exported || 0) + (statusCounts.merged || 0)) || successfulCycles.length;
  const countRunning = Number(statusCounts.running || cycles.filter((c) => c.status === 'running').length);
  const countDiscarded = Number(statusCounts.discarded || cycles.filter((c) => c.status === 'discarded').length);
  const countDeferred = Number(statusCounts.deferred || cycles.filter((c) => c.status === 'deferred').length);
  const filteredCycles = (() => {
    if (kzState.cycleFilter === 'success') return successfulCycles;
    if (kzState.cycleFilter === 'running') return cycles.filter((c) => c.status === 'running');
    if (kzState.cycleFilter === 'discarded') return cycles.filter((c) => c.status === 'discarded' || c.status === 'failed' || c.status === 'rolled_back');
    if (kzState.cycleFilter === 'deferred') return cycles.filter((c) => c.status === 'deferred');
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
  const tokAllTime = Number(tokTel.tokens_all_time ?? tokTodayEff);
  const tokAvgCycle = Number(tokTel.avg_tokens_per_cycle || 0);
  const recentTokList = Array.isArray(tokTel.recent_cycle_tokens) ? tokTel.recent_cycle_tokens : [];
  const maxRecentTok = Math.max(1, ...recentTokList.map((x) => Number(x.tokens_used || 0)));
  const cycCapRaw = Number(dir.max_cycles_per_day ?? 0);
  const cycUnlimited = Boolean(dir.cycle_limit_unlimited) || cycCapRaw <= 0;
  const missionGoal = String(dir.mission_goal || 'Ưu tiên 24/7 tối ưu chính SoftwareFactory trước: tổng hợp tín hiệu từ nhiều session chat/planning, human feedback, lỗi thực tế và luồng làm lại website theo link để chuẩn hóa mọi luồng build app web, check lỗi và tự tối ưu.');
  const sigCounts = kzState.statusData.signal_counts || (dir.last_signal_digest && dir.last_signal_digest.summary_counts) || {};
  const policyLabel = prof.merge_policy === 'auto_branch'
    ? '⎇ AUTO-BRANCH + GitHub Push (Duyệt người khi Merge main)'
    : prof.merge_policy === 'auto_merge_main'
      ? 'FULL ZERO-HUMAN → main (+ H1 Auto-Rollback)'
      : (prof.merge_policy || 'auto_branch');

  el.innerHTML = `
    <div class="card" style="margin-bottom:12px;border-color:${dir.enabled ? 'var(--green)' : 'var(--border)'}">
      <div class="cp-card-head" style="flex-wrap:wrap;gap:8px">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <h3 style="margin:0">♾️ Autonomous Kaizen Factory (24/7 Self-Optimization)</h3>
          ${dir.enabled ? pill('● LOOP ACTIVE 24/7', 'var(--green)') : pill('⏸ KILL-SWITCH PAUSED', 'var(--yellow)')}
          ${pill('🏭 FACTORY CORE', 'var(--accent)')}
          ${pill(`⚡ Song song: ${activeParallel}/${maxParallel}`, activeParallel > 0 ? 'var(--cyan)' : 'var(--muted)')}
          ${tokUnlimited ? pill('∞ Unlimited Token', 'var(--green)') : pill(`Cap ${fmtTokens(tokCapRaw)}`, 'var(--yellow)')}
          ${pill(policyLabel, prof.merge_policy === 'auto_branch' ? 'var(--cyan)' : 'var(--muted)')}
          ${criticFailoverActive ? pill(`⚠️ ${codexQuotaNote} → Critic: ${criticFailover.fallback_model || criticFailover.fallback_gateway}`, 'var(--yellow)') : ''}
          ${pendingApprovals.length ? pill(`⏳ Chờ duyệt Merge main: ${pendingApprovals.length}`, 'var(--yellow)') : ''}
        </div>
        <div class="cp-inline-controls" style="flex-wrap:wrap;gap:6px">
          <select id="kz-parallel-select" class="btn btn-xs" style="min-width:118px" title="Số vòng tối ưu chạy song song đồng thời (mỗi vòng cô lập trong Git worktree riêng)">
            ${[1, 2, 3, 4, 5, 6].map((n) => `<option value="${n}" ${n === maxParallel ? 'selected' : ''}>⚡ ${n} luồng song song</option>`).join('')}
          </select>
          <button class="btn btn-xs" id="kz-self-audit-btn" ${kzState.busy ? 'disabled' : ''} title="Tổng hợp tín hiệu từ sessions, human feedback, lỗi & website missions + chạy Multi-Agent Self-Audit">
            🧠 Self-Audit Factory
          </button>
          <button class="btn btn-xs ${dir.enabled ? '' : 'btn-primary'}" id="kz-toggle-director-btn" style="border-color:${dir.enabled ? 'var(--red)' : 'var(--green)'};color:${dir.enabled ? 'var(--red)' : 'var(--green)'}">
            ${dir.enabled ? '⏹ Pause Loop' : '▶ Activate 24/7 Loop'}
          </button>
        </div>
      </div>

      <!-- 24/7 Factory-First Strategic Goal & Multi-Source Telemetry Strip -->
      <div style="padding:8px 10px;border:1px solid var(--border);border-radius:6px;background:var(--bg);margin:8px 0;font-size:11.5px">
        <div style="display:flex;align-items:flex-start;justify-content:space-between;gap:8px;flex-wrap:wrap">
          <div style="flex:1;min-width:240px">
            <span style="font-weight:700;color:var(--accent)">🎯 Mục tiêu 24/7:</span>
            <span style="color:var(--text)">${esc(missionGoal)}</span>
          </div>
          <div class="mono" style="font-size:10.5px;color:var(--muted);white-space:nowrap">
            Last Self-Audit: <strong>${esc(dir.last_self_audit_at ? fmtShortTime(dir.last_self_audit_at) : 'chưa chạy')}</strong>
          </div>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:6px">
          ${pill(`💬 Sessions/Plans: ${Number(sigCounts.sessions_total || 0)} (${Number(sigCounts.factory_plans_count || 0)} plans)`, 'var(--cyan)')}
          ${pill(`🗣️ Human Feedback: ${Number(sigCounts.human_feedback_count || 0) + Number(sigCounts.human_friction_count || 0)}`, 'var(--accent)')}
          ${pill(`🐛 Errors/Findings: ${Number(sigCounts.failed_runs_count || 0)} runs · ${Number(sigCounts.open_findings_count || 0)} findings`, Number(sigCounts.failed_runs_count || 0) > 0 ? 'var(--yellow)' : 'var(--muted)')}
          ${pill(`🌐 Website Missions: ${Number(sigCounts.website_missions_count || 0)} (${Number(sigCounts.website_failover_count || 0)} failover · ${Number(sigCounts.website_consensus_rejects || 0)} reject)`, Number(sigCounts.website_failover_count || 0) > 0 ? 'var(--yellow)' : 'var(--green)')}
          ${pill(`🔁 Kaizen Discarded: ${Number(sigCounts.kaizen_discarded_count || 0)}`, 'var(--muted)')}
        </div>
      </div>

      <!-- Global Kaizen Telemetry (Live Token Consumption Monitor + Parallel Cycles) -->
      <div style="display:grid;grid-template-columns:1.35fr 1fr 1fr 1fr;gap:8px;margin:10px 0;font-size:11.5px">
        <div style="padding:8px 10px;border:1px solid var(--border);border-radius:6px;background:var(--bg)">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
            <span style="color:var(--muted)">Token Tiêu Thụ (Giám sát)</span>
            <span class="mono" style="font-size:10px;color:var(--green)">${tokUnlimited ? '∞ Unlimited' : `Cap ${fmtTokens(tokCapRaw)}`}</span>
          </div>
          <div class="mono" style="font-size:13.5px;font-weight:700;margin-top:2px;color:var(--text);display:flex;align-items:center;gap:6px;flex-wrap:wrap">
            <span>Hôm nay: <strong style="color:var(--green)">${fmtTokens(tokTodayEff)}</strong></span>
            ${tokInFlight > 0 ? `<span style="font-size:10.5px;color:var(--cyan);font-weight:600">(+${fmtTokens(tokInFlight)} đang chạy)</span>` : ''}
          </div>
          <div class="mono" style="font-size:10.5px;color:var(--muted);margin-top:2px">
            24h: <strong>${fmtTokens(tok24h)}</strong> · Tổng: <strong>${fmtTokens(tokAllTime)}</strong> · TB/vòng: <strong>${fmtTokens(tokAvgCycle)}</strong>
          </div>
          ${recentTokList.length ? `
            <div style="display:flex;align-items:flex-end;gap:2px;height:14px;margin-top:5px" title="Tiêu thụ token 10 vòng gần nhất (từ cũ → mới)">
              ${recentTokList.slice().reverse().map((rt) => {
                const hPct = Math.max(18, Math.round((Number(rt.tokens_used || 0) / maxRecentTok) * 100));
                const clr = rt.is_live ? 'var(--cyan)' : (rt.status === 'merged' || rt.status === 'exported' ? 'var(--green)' : 'var(--accent)');
                return `<span style="flex:1;height:${hPct}%;background:${clr};opacity:${rt.is_live ? '1' : '0.75'};border-radius:2px" title="${esc(rt.id.slice(-8))} (${esc(rt.status)}): ${fmtTokens(rt.tokens_used)} tok"></span>`;
              }).join('')}
            </div>
          ` : `<div style="height:4px;background:var(--border);border-radius:3px;margin-top:6px"><div style="height:100%;width:100%;background:var(--green);opacity:0.35;border-radius:3px"></div></div>`}
        </div>
        <div style="padding:8px 10px;border:1px solid var(--border);border-radius:6px;background:var(--bg)">
          <div style="color:var(--muted)">Cycles Today / Parallel</div>
          <div class="mono" style="font-size:13px;font-weight:700;margin-top:2px">${dir.cycles_today || 0} / ${cycUnlimited ? '∞' : cycCapRaw} · <span style="color:var(--green)">${dir.total_merged_cycles || 0} merged</span></div>
          <div class="mono" style="font-size:10.5px;color:var(--muted)">Đang chạy: <strong style="color:${activeParallel > 0 ? 'var(--cyan)' : 'var(--muted)'}">${activeParallel}/${maxParallel}</strong> · Discarded: ${dir.total_discarded_cycles || 0}</div>
        </div>
        <div style="padding:8px 10px;border:1px solid var(--border);border-radius:6px;background:var(--bg)">
          <div style="color:var(--muted)">3D Frontier Composite</div>
          <div class="mono" style="font-size:13px;font-weight:700;margin-top:2px;color:var(--accent)">${snap ? Number(snap.composite_score || 100).toFixed(1) : '—'} <span style="font-size:10.5px;color:var(--muted)">(S:${snap ? Number(snap.space_score).toFixed(0) : '—'} T:${snap ? Number(snap.time_score).toFixed(0) : '—'} E:${snap ? Number(snap.energy_score).toFixed(0) : '—'})</span></div>
          <div class="mono" style="font-size:10.5px;color:var(--muted)">SHA: ${snap?.git_sha ? esc(snap.git_sha.slice(0, 10)) : 'chưa scan'}</div>
        </div>
        <div style="padding:8px 10px;border:1px solid ${criticFailoverActive ? 'var(--yellow)' : 'var(--border)'};border-radius:6px;background:var(--bg)">
          <div style="color:var(--muted)">Multi-CLI Role Routing</div>
          <div class="mono" style="font-size:11.5px;font-weight:700;margin-top:2px;color:var(--green)">⚡ Exec: ${esc(execGw)}</div>
          ${criticFailoverActive ? `
            <div class="mono" style="font-size:10.5px;color:var(--yellow);white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="${esc(`${codexQuotaNote} · ${criticFailover.reason || ''} → Fallback READ-ONLY: ${criticFailover.fallback_model} (${criticFailover.fallback_gateway})`)}">
              ⚠️ ${esc(codexQuotaNote)} → ${esc(criticFailover.fallback_model || criticFailover.fallback_gateway)}
            </div>
          ` : `
            <div class="mono" style="font-size:10.5px;color:${extCritics.length ? 'var(--cyan)' : 'var(--muted)'};white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="${esc(hasAstraMajor ? `Major Critic: ${majorCriticGw}/${majorCriticModel} · All Critics: ${extCritics.join(', ')}` : (extCritics.join(', ') || 'Auto-enrolls Claude/DeepSeek/Codex as READ-ONLY critics when plugged in'))}">
              🧠 ${hasAstraMajor ? `Major: ${esc(majorCriticModel)} (${esc(majorCriticGw)})` : `Critics: ${esc(extCritics.length ? extCritics.join(', ') : 'Auto-enroll khi cắm Claude/DeepSeek')}`}
            </div>
          `}
        </div>
      </div>

      <!-- Director Live Heartbeat, RAM Admission (>4 GB) & Parallel Running Workers -->
      <div style="padding:8px 10px;border:1px solid ${liveCycles.length ? 'var(--accent)' : 'var(--border)'};border-radius:6px;background:var(--bg);margin-bottom:10px;font-size:11px">
        <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            ${pill(`RAM trống: ${fmtRamGb(availRamMb)} (ngưỡng > ${fmtRamGb(minRamMb)})`, ramOk ? 'var(--green)' : 'var(--red)')}
            ${pill(`⚡ Luồng đang chạy: ${liveCycles.length}/${maxParallel}`, liveCycles.length > 0 ? 'var(--cyan)' : 'var(--muted)')}
            <span class="mono" style="color:var(--muted)">Last tick: <strong>${esc(fmtShortTime(dir.last_tick_at))}</strong></span>
          </div>
          <div class="mono" style="color:var(--muted);font-size:10.5px;max-width:100%;overflow:hidden;text-overflow:ellipsis">
            ${tickResults.length
              ? tickResults.slice(0, 3).map((r) => `${r.project_slug}: ${r.error ? 'err: ' + r.error : (r.spawned ? `đã kích hoạt +${r.spawned} (${r.active_parallel || liveCycles.length}/${r.max_parallel || maxParallel})` : (r.deferred ? 'hoãn (' + fmtTickReason(r.reason) + ')' : (r.merged ? 'merged ✓' : fmtTickReason(r.reason))))}`).join(' · ')
              : (dir.enabled ? 'Chờ nhịp heartbeat kế tiếp...' : `Đang tạm dừng: ${dir.paused_reason || 'manual'}`)}
            ${lastManual && (lastManual.deferred || lastManual.status === 'error')
              ? ` · Manual(${lastManual.project_slug}): ${fmtTickReason(lastManual.reason)}`
              : ''}
          </div>
        </div>
        ${liveCycles.length ? `
          <div style="display:flex;flex-direction:column;gap:5px;margin-top:7px;padding-top:7px;border-top:1px solid var(--border)">
            ${liveCycles.map((lc, idx) => {
              const exactTok = Number(lc.tokens_used || 0);
              const estTok = Number(lc.estimated_stream_tokens || 0);
              const dispTok = Math.max(exactTok, estTok);
              const tokLabel = dispTok > 0 ? `${exactTok >= estTok ? '' : '~'}${fmtTokens(dispTok)} tok` : 'đang đo tok...';
              const tokDetail = `Pre-critic: ${fmtTokens(lc.pre_critic_tokens || 0)} · Exec: ${fmtTokens(lc.exec_tokens || 0)} · Post-critic: ${fmtTokens(lc.post_critic_tokens || 0)}`;
              return `
                <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;font-size:11px">
                  <div style="display:flex;align-items:center;gap:6px;min-width:0;flex:1">
                    ${pill(`#${idx + 1}`, 'var(--accent)')}
                    ${axisBadge(lc.planning_phase || 'energy')}
                    <span class="mono" style="color:var(--text);font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="${esc(lc.prompt_preview || '')}">
                      ${esc(lc.prompt_preview || lc.project_slug)}
                    </span>
                    <span class="mono" style="color:var(--cyan);font-size:10.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="${esc(lc.stage || '')}">
                      · ${esc(lc.stage || 'running')}
                    </span>
                  </div>
                  <div class="mono" style="display:flex;align-items:center;gap:8px;white-space:nowrap;font-size:10.5px">
                    <span style="color:var(--green);font-weight:600" title="${esc(tokDetail)}">${esc(tokLabel)}</span>
                    <span style="color:var(--muted)">${Math.round((lc.elapsed_ms || 0) / 1000)}s</span>
                  </div>
                </div>
              `;
            }).join('')}
          </div>
        ` : ''}
      </div>

      <!-- 3D Axis Breakdown Strip -->
      ${snap ? `
        <div style="display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;margin-bottom:10px;font-size:11.5px">
          <div style="padding:8px 10px;border:1px solid var(--border);border-radius:6px">
            <div style="margin-bottom:4px">${axisBadge('space')}</div>
            <div class="mono">LOC: <strong>${snap.effective_loc}</strong> (${snap.source_files_count} files)</div>
            <div class="mono" style="color:var(--muted)">Bundle: ${Number(snap.bundle_size_kb || 0).toFixed(1)} KB (JS ${Number(snap.client_js_kb || 0).toFixed(1)} KB)</div>
            <div class="mono" style="color:var(--muted)">Dead exports: ${snap.dead_export_candidates} · Dup ~${snap.duplicate_lines_est}L · Deps: ${snap.dependency_count}</div>
          </div>
          <div style="padding:8px 10px;border:1px solid var(--border);border-radius:6px">
            <div style="margin-bottom:4px">${axisBadge('time')}</div>
            <div class="mono">Typecheck: <strong>${snap.typecheck_ms != null ? snap.typecheck_ms + 'ms' : '—'}</strong> · Test: <strong>${snap.test_ms != null ? snap.test_ms + 'ms' : '—'}</strong></div>
            <div class="mono" style="color:var(--muted)">HTTP P95: ${snap.http_p95_ms != null ? snap.http_p95_ms + 'ms' : '—'} · SymIdx: ${snap.symbol_index_ms != null ? snap.symbol_index_ms + 'ms' : '—'}</div>
            <div class="mono" style="color:var(--muted)">Perf Hotspots: <strong>${snap.perf_hotspots_count}</strong></div>
          </div>
          <div style="padding:8px 10px;border:1px solid var(--border);border-radius:6px">
            <div style="margin-bottom:4px">${axisBadge('energy')}</div>
            <div class="mono">Context Est: <strong>${fmtTokens(snap.context_tokens_est)}</strong> tok</div>
            <div class="mono" style="color:var(--muted)">Tests: <span style="color:var(--green)">${snap.test_passed} pass</span> / <span style="color:${snap.test_failed ? 'var(--red)' : 'var(--muted)'}">${snap.test_failed} fail</span></div>
            <div class="mono" style="color:var(--muted)">Type errs: ${snap.type_errors} · Lint errs: ${snap.lint_errors}</div>
          </div>
        </div>
      ` : `
        <div style="padding:10px;border:1px dashed var(--border);border-radius:6px;margin-bottom:10px;font-size:12px;color:var(--muted)">
          Chưa có 3D Baseline Snapshot cho <strong>${esc(kzState.selectedSlug)}</strong>. Director đang tự động quét 3D (0-Token), đề xuất cơ hội tối ưu và tự chạy theo hàng đợi.
        </div>
      `}

      <!-- Dedicated Successful Optimizations & Pending Merge Approvals Strip -->
      <div style="padding:8px 10px;border:1px solid ${successfulCycles.length ? 'var(--green)' : 'var(--border)'};border-radius:6px;background:var(--bg);margin-bottom:10px;font-size:11.5px">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
          <strong style="color:${successfulCycles.length ? 'var(--green)' : 'var(--muted)'}">
            ✅ Tối Ưu Thành Công &amp; Nhánh Chờ Duyệt Merge (${countSuccess})
          </strong>
          <span class="mono" style="font-size:10.5px;color:var(--muted)">
            Đã merge main: ${Number(statusCounts.merged || 0)} · Nhánh chờ duyệt: ${Number(statusCounts.exported || 0)} · Phản biện đa vòng tự động (tối đa 3 vòng/task)
          </span>
        </div>
        ${successfulCycles.length ? `
          <div style="display:flex;flex-direction:column;gap:6px;margin-top:6px;max-height:220px;overflow-y:auto">
            ${successfulCycles.map((c) => {
              const awaitingMerge = c.status === 'exported' && c.exported_branch && c.approval_status !== 'approved_merged' && c.approval_status !== 'rejected';
              const roundsDone = Number(c.council_verdict?.rounds_completed || 0);
              return `
                <div style="padding:6px 8px;border:1px solid ${awaitingMerge ? 'var(--yellow)' : 'var(--green)'};border-radius:6px;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
                  <div style="min-width:0;flex:1">
                    <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                      ${cycleBadge(c.status)} ${axisBadge(c.axis)}
                      ${roundsDone > 1 ? pill(`💬 ${roundsDone} vòng phản biện`, 'var(--cyan)') : ''}
                      <span class="mono" style="font-size:10.5px;color:var(--green)">${fmtTokens(c.tokens_used)} tok</span>
                      ${c.exported_branch ? `<span class="mono" style="font-size:10.5px;color:var(--cyan)">⎇ ${esc(c.exported_branch)}</span>` : ''}
                      ${c.pr_url ? `<a href="${esc(c.pr_url)}" target="_blank" rel="noopener noreferrer" class="mono" style="font-size:10.5px;color:var(--cyan);text-decoration:underline">GitHub PR</a>` : ''}
                    </div>
                    <div style="font-size:11px;color:var(--text);margin-top:3px">${esc(c.summary || '—')}</div>
                  </div>
                  <div style="display:flex;gap:4px;align-items:center">
                    <button class="btn btn-xs kz-view-cycle-btn" data-cycle-id="${esc(c.id)}">🔍 Xem full</button>
                    ${awaitingMerge ? `
                      <button class="btn btn-xs btn-primary kz-approve-merge-btn" data-cycle-id="${esc(c.id)}" ${kzState.busy ? 'disabled' : ''}>✅ Merge → main</button>
                      <button class="btn btn-xs kz-reject-merge-btn" data-cycle-id="${esc(c.id)}" style="color:var(--red);border-color:var(--red)" ${kzState.busy ? 'disabled' : ''}>✕ Reject</button>
                    ` : ''}
                  </div>
                </div>
              `;
            }).join('')}
          </div>
        ` : `<div style="font-size:11px;color:var(--muted);margin-top:4px">Chưa có nhánh nào vượt qua Hội đồng >80% (các vòng mới đã bật vòng lặp phản biện &amp; tự sửa 3 vòng giữa Builder ↔ GPT-6.3-Astra — khi đạt sẽ hiện ngay tại đây).</div>`}
      </div>

      <!-- Top-ROI Opportunities & Recent Cycles (Full Scroll + Filter Tabs + Click-to-View Full Modal) -->
      <div style="display:grid;grid-template-columns:1.1fr 1.15fr;gap:10px">
        <div>
          <div style="font-size:11.5px;font-weight:700;margin-bottom:6px;color:var(--muted)">🎯 AUTO-QUEUE · TOP ROI OPPORTUNITIES (${activeOpps.length})</div>
          <div style="display:flex;flex-direction:column;gap:5px;max-height:460px;overflow-y:auto;padding-right:4px">
            ${(() => {
              let openRank = 0;
              return activeOpps.map((o) => {
                const st = String(o.status || 'open').toLowerCase();
                let queuePill = pill('● Đang chạy', 'var(--accent)');
                if (st === 'open') {
                  openRank += 1;
                  queuePill = pill(openRank === 1 ? '🤖 Kế tiếp #1' : `🤖 Tự chạy #${openRank}`, openRank === 1 ? 'var(--green)' : 'var(--cyan)');
                }
                return `
              <div style="padding:6px 8px;border:1px solid ${st === 'running' ? 'var(--accent)' : 'var(--border)'};border-radius:6px;font-size:11.5px;display:flex;justify-content:space-between;align-items:center;gap:8px">
                <div style="min-width:0">
                  <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                    ${axisBadge(o.axis)}
                    ${o.decision_impact?.is_major ? pill(`🧠 ${o.decision_impact.required_critic_model || 'gpt-6.3-astra'}`, 'var(--cyan)') : ''}
                    <strong style="font-size:11.5px">${esc(o.title)}</strong>
                  </div>
                  <div class="mono" style="font-size:10.5px;color:var(--muted);margin-top:2px">
                    ROI ${Number(o.roi_score || 0).toFixed(2)} · +${Number(o.expected_gain_pct || 0).toFixed(1)}% · ~${fmtTokens(o.estimated_tokens)} tok
                    ${Array.isArray(o.target_paths) && o.target_paths.length ? ` · ${esc(o.target_paths.slice(0, 2).join(', '))}${o.target_paths.length > 2 ? ` +${o.target_paths.length - 2}` : ''}` : ''}
                  </div>
                </div>
                ${queuePill}
              </div>
                `;
              }).join('');
            })() || '<div style="font-size:11.5px;color:var(--muted)">Hàng đợi hiện tại đã xử lý xong — các mục đã chạy/từ chối nằm ở cột Lịch sử bên phải.</div>'}
          </div>
        </div>
        <div>
          <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:6px">
            <div style="font-size:11.5px;font-weight:700;color:var(--muted)">📜 RECENT KAIZEN CYCLES (${filteredCycles.length}/${cycles.length})</div>
            <div style="display:flex;gap:4px;flex-wrap:wrap">
              ${[
                { k: 'all', label: `Tất cả (${cycles.length})` },
                { k: 'success', label: `✅ Thành công (${countSuccess})` },
                { k: 'running', label: `● Chạy (${countRunning})` },
                { k: 'discarded', label: `✕ Loại (${countDiscarded})` },
                { k: 'deferred', label: `⏸ Hoãn (${countDeferred})` },
              ].map((t) => `<button class="btn btn-xs kz-cycle-filter-btn ${kzState.cycleFilter === t.k ? 'btn-primary' : ''}" data-filter="${t.k}" style="padding:1px 6px;font-size:10px">${esc(t.label)}</button>`).join('')}
            </div>
          </div>
          <div style="display:flex;flex-direction:column;gap:5px;max-height:460px;overflow-y:auto;padding-right:4px">
            ${filteredCycles.map((c) => {
              const live = liveById.get(String(c.id || ''));
              const cTok = live
                ? Math.max(Number(c.tokens_used || 0), Number(live.tokens_used || 0), Number(live.estimated_stream_tokens || 0))
                : Number(c.tokens_used || 0);
              const isEstLive = Boolean(live && Number(live.estimated_stream_tokens || 0) > Number(live.tokens_used || 0));
              const cSummary = (c.status === 'running' && live?.stage)
                ? `${live.prompt_preview ? live.prompt_preview + ' — ' : ''}${live.stage}`
                : (c.summary || c.rollback_reason || '—');
              const roundsDone = Number(c.council_verdict?.rounds_completed || 0);
              const hasDetail = Boolean(
                c.council_verdict?.pre_critique
                || (Array.isArray(c.council_verdict?.debate_transcript) && c.council_verdict.debate_transcript.length)
                || (Array.isArray(c.council_verdict?.votes) && c.council_verdict.votes.length)
                || (cSummary && cSummary.length > 140)
              );
              const awaitingMerge = c.status === 'exported' && c.exported_branch && c.approval_status !== 'approved_merged' && c.approval_status !== 'rejected';
              return `
              <div style="padding:6px 8px;border:1px solid ${awaitingMerge ? 'var(--yellow)' : (c.status === 'merged' ? 'var(--green)' : (c.status === 'running' ? 'var(--accent)' : 'var(--border)'))};border-radius:6px;font-size:11.5px">
                <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap">
                  <span style="display:flex;align-items:center;gap:4px;flex-wrap:wrap">
                    ${cycleBadge(c.status)} ${axisBadge(c.axis)}
                    ${roundsDone > 1 ? pill(`💬 ${roundsDone} vòng`, 'var(--cyan)') : ''}
                    ${c.council_verdict?.astra_pre_rejected
                      ? pill('🧠 gpt-6.3-astra veto', 'var(--red)')
                      : (c.council_verdict?.astra_reviewed
                        ? pill('🧠 gpt-6.3-astra ✓', 'var(--cyan)')
                        : (c.council_verdict?.decision_impact?.is_major ? pill('MAJOR', 'var(--yellow)') : ''))}
                  </span>
                  <span style="display:flex;align-items:center;gap:6px">
                    <span class="mono" style="font-size:10.5px;color:${cTok > 0 ? 'var(--green)' : 'var(--muted)'}">${isEstLive ? '~' : ''}${fmtTokens(cTok)} tok · ${c.merged_sha ? esc(c.merged_sha.slice(0, 8)) : esc(c.id.slice(-8))}</span>
                    ${hasDetail ? `<button class="btn btn-xs kz-view-cycle-btn" data-cycle-id="${esc(c.id)}" style="padding:1px 6px;font-size:10px" title="Xem đầy đủ toàn bộ phản biện & phiếu hội đồng">🔍 Xem full</button>` : ''}
                  </span>
                </div>
                <div style="font-size:11px;color:var(--muted);margin-top:3px;white-space:pre-wrap;line-height:1.4">${esc(cSummary)}</div>
                ${awaitingMerge ? `
                  <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-top:5px;flex-wrap:wrap">
                    <span class="mono" style="font-size:10px;color:var(--cyan)">
                      ⎇ ${esc(c.exported_branch)}${c.pushed_remote ? ' · ↑ ' + esc(c.pushed_remote) : ''}
                      ${c.pr_url ? ` · <a href="${esc(c.pr_url)}" target="_blank" rel="noopener noreferrer" style="color:var(--cyan);text-decoration:underline">GitHub PR</a>` : ''}
                    </span>
                    <span style="display:flex;gap:4px">
                      <button class="btn btn-xs btn-primary kz-approve-merge-btn" data-cycle-id="${esc(c.id)}" ${kzState.busy ? 'disabled' : ''}>✅ Approve &amp; Merge → main</button>
                      <button class="btn btn-xs kz-reject-merge-btn" data-cycle-id="${esc(c.id)}" style="color:var(--red);border-color:var(--red)" ${kzState.busy ? 'disabled' : ''}>✕ Reject</button>
                    </span>
                  </div>
                ` : ''}
              </div>
              `;
            }).join('') || '<div style="font-size:11.5px;color:var(--muted)">Không có vòng tối ưu nào trong bộ lọc này.</div>'}
          </div>
        </div>
      </div>

      <!-- Phase 10C: Replaceable Capability Slot Matrix & Daily GitHub Scout (Track A vs Track B) -->
      <div style="margin-top:12px;padding-top:10px;border-top:1px solid var(--border)">
        <div class="cp-card-head" style="flex-wrap:wrap;gap:8px;margin-bottom:8px">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <strong style="font-size:12.5px">⚔️ Capability Slot Matrix (1 Champion / Slot) &amp; 24/7 Multi-Source Knowledge Radar</strong>
            ${pill(`Slots: ${slotMatrix.length}`, 'var(--cyan)')}
            ${pill(`Track B Watchlist: ${watchlist.length}`, 'var(--muted)')}
            ${pill(`🌐 Multi-Source Radar: ${Number(knowledgeRadar.total_items || knowledgeItems.length || 0)}`, 'var(--green)')}
          </div>
          <div class="cp-inline-controls" style="flex-wrap:wrap;gap:6px">
            <input id="kz-scout-repo-input" class="input" placeholder="owner/repo hoặc GitHub URL..." style="font-size:11.5px;padding:4px 8px;width:210px" />
            <button class="btn btn-xs btn-primary" id="kz-scout-eval-btn" ${kzState.busy ? 'disabled' : ''}>⚔️ Test &amp; So sánh</button>
            <button class="btn btn-xs" id="kz-scout-dry-btn" ${kzState.busy ? 'disabled' : ''}>🔎 Scout Dry-Run</button>
            <button class="btn btn-xs" id="kz-scout-run-btn" ${kzState.busy ? 'disabled' : ''}>🚀 Daily Scout + Arena</button>
            <button class="btn btn-xs" id="kz-knowledge-refresh-btn" ${kzState.busy ? 'disabled' : ''}>🌐 Refresh Knowledge (HN/HF/arXiv)</button>
            <button class="btn btn-xs" id="kz-scout-prune-btn" ${kzState.busy ? 'disabled' : ''}>🧹 Prune Anti-Entropy</button>
          </div>
        </div>
        <div style="display:grid;grid-template-columns:1.35fr 1fr;gap:10px">
          <div style="display:flex;flex-direction:column;gap:5px;max-height:200px;overflow:auto">
            ${slotMatrix.map((s) => {
              const p = s.primary || {};
              const fb = (s.fallbacks || [])[0];
              return `
                <div style="padding:6px 8px;border:1px solid var(--border);border-radius:6px;font-size:11.5px;display:flex;justify-content:space-between;align-items:center;gap:8px">
                  <div style="min-width:0">
                    <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                      ${axisBadge(s.axis_focus)}
                      <strong class="mono" style="font-size:11px">${esc(s.slot_key)}</strong>
                      <span style="color:var(--green);font-weight:600">→ ${esc(p.resource_id || 'empty')}</span>
                    </div>
                    <div class="mono" style="font-size:10.5px;color:var(--muted);margin-top:2px">
                      Arena ${Number(p.arena_score || 0).toFixed(1)} · ${p.execution_ms != null ? p.execution_ms + 'ms' : '—'} · ${Number(p.footprint_kb || 0).toFixed(0)}KB · deps:${p.dependency_count ?? 0}${fb ? ' · fb: ' + esc(fb.resource_id) : ''}${s.retired_count ? ' · retired:' + s.retired_count : ''}
                    </div>
                  </div>
                </div>
              `;
            }).join('') || '<div style="font-size:11.5px;color:var(--muted)">Chưa có Capability Slot nào.</div>'}
          </div>
          <div>
            <div style="font-size:11px;font-weight:700;margin-bottom:4px;color:var(--muted)">📝 TRACK B · IDEA WATCHLIST (Chỉ ghi chú, KHÔNG tải/cài) ${scoutRuns.length ? `· Last run: ${esc(scoutRuns[0].status)}` : ''}</div>
            <div style="display:flex;flex-direction:column;gap:4px;max-height:175px;overflow:auto">
              ${watchlist.slice(0, 8).map((w) => `
                <div style="padding:5px 8px;border:1px solid var(--border);border-radius:6px;font-size:11px">
                  <div style="display:flex;justify-content:space-between;gap:6px">
                    <a href="${esc(w.repo_url)}" target="_blank" rel="noopener noreferrer" class="mono" style="color:var(--cyan);font-weight:600">${esc(w.repo_full_name)}</a>
                    <span class="mono" style="color:var(--muted)">★ ${w.stars}${w.star_velocity > 0 ? ' (+' + w.star_velocity + ')' : ''}</span>
                  </div>
                  <div style="color:var(--muted);margin-top:2px">${esc(w.why_useful || '—')}</div>
                  ${w.future_trigger ? `<div class="mono" style="font-size:10px;color:var(--yellow);margin-top:2px">Trigger: ${esc(w.future_trigger)}</div>` : ''}
                </div>
              `).join('') || '<div style="font-size:11px;color:var(--muted)">Chưa có repo ngoài lề nào trong watchlist (lưu gọn tại knowledge-base/tech-radar/github-watchlist.md).</div>'}
            </div>
          </div>
        </div>
      </div>
    </div>
  `;

  el.querySelectorAll('.kz-cycle-filter-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      kzState.cycleFilter = btn.getAttribute('data-filter') || 'all';
      renderKaizenPanel();
    });
  });

  el.querySelectorAll('.kz-view-cycle-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      const cid = btn.getAttribute('data-cycle-id') || '';
      const cyc = cycleById.get(cid);
      if (cyc) openCycleDetailModal(cyc, liveById.get(cid));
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
          data?.ok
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

  el.querySelectorAll('.kz-approve-merge-btn').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const cid = btn.getAttribute('data-cycle-id') || '';
      if (!cid) return;
      kzState.busy = true;
      renderKaizenPanel();
      try {
        const { data } = await kzApi(`/api/kaizen/cycles/${encodeURIComponent(cid)}/approve`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ approved_by: 'dashboard_ui', push_main: true }),
        });
        if (typeof window.toast === 'function') {
          window.toast(
            data?.merged
              ? `✅ Đã merge vào main (${String(data?.cycle?.merged_sha || '').slice(0, 8)})${data?.main_pushed ? ' & push GitHub' : ''}`
              : data?.rolled_back
                ? '↩️ Post-Merge H1 fail — đã auto-rollback an toàn'
                : `❌ ${data?.error || 'Merge failed'}`
          );
        }
        if (typeof kzState.onMutated === 'function') kzState.onMutated();
      } finally {
        kzState.busy = false;
        await refreshKaizen();
      }
    });
  });

  el.querySelectorAll('.kz-reject-merge-btn').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const cid = btn.getAttribute('data-cycle-id') || '';
      if (!cid) return;
      kzState.busy = true;
      renderKaizenPanel();
      try {
        const { data } = await kzApi(`/api/kaizen/cycles/${encodeURIComponent(cid)}/reject`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ rejected_by: 'dashboard_ui', reason: 'Rejected from Control Plane UI' }),
        });
        if (typeof window.toast === 'function') {
          window.toast(data?.ok ? '✕ Đã từ chối nhánh tối ưu (giữ nguyên main)' : `❌ ${data?.error}`);
        }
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

export async function mountKaizenControl(containerEl, opts = {}) {
  kzState.rootEl = containerEl;
  kzState.projects = Array.isArray(opts.projects) ? opts.projects : [];
  kzState.onMutated = opts.onMutated || null;
  if (kzState.pollTimer) {
    clearInterval(kzState.pollTimer);
    kzState.pollTimer = null;
  }
  await refreshKaizen();
  kzState.pollTimer = setInterval(() => {
    if (!kzState.rootEl || !kzState.rootEl.isConnected) {
      clearInterval(kzState.pollTimer);
      kzState.pollTimer = null;
      return;
    }
    if (!kzState.busy) {
      refreshKaizen();
    }
  }, 12000);
}
