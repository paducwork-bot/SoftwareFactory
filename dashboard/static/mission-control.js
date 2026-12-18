// Phase 8: Long-Horizon Autonomous Mission Control UI (ES Module, Zero-Build)
// Streamlined command bar, mission switcher, hairline 8-phase stepper,
// 4-cell Parity ribbon, AI Org Chart, >80% Consensus Council, REA Obligations & Timeline.

import { apiJson as mcApi } from './api-json.js?v=1';

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function pill(label, colorVar = 'var(--muted)') {
  return `<span class="mono" style="display:inline-flex;align-items:center;padding:1.5px 7.5px;border-radius:999px;font-size:10.5px;line-height:1.4;white-space:nowrap;border:1px solid ${colorVar};color:${colorVar}">${esc(label)}</span>`;
}

function fmtShortTime(isoStr) {
  if (!isoStr) return '—';
  const raw = String(isoStr).trim();
  const norm = /([zZ]|[+-]\d{2}:?\d{2})$/.test(raw) ? raw : raw.replace(' ', 'T') + 'Z';
  const d = new Date(norm);
  if (Number.isNaN(d.getTime())) return raw.slice(0, 19).replace('T', ' ');
  const pad = (n) => String(n).padStart(2, '0');
  return `${pad(d.getDate())}/${pad(d.getMonth() + 1)} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function missionStatusMeta(status) {
  switch (String(status || '').toLowerCase()) {
    case 'running':
      return { label: '● Đang chạy', color: 'var(--accent)' };
    case 'org_provisioning':
      return { label: '● Lập Org AI', color: 'var(--cyan)' };
    case 'consensus_review':
      return { label: '● Biểu quyết >80%', color: 'var(--cyan)' };
    case 'preflight':
      return { label: '● Preflight', color: 'var(--accent)' };
    case 'awaiting_resources':
      return { label: '⏳ Chờ tài nguyên', color: 'var(--yellow)' };
    case 'paused':
      return { label: '⏸ Tạm dừng', color: 'var(--muted)' };
    case 'completed':
      return { label: '✓ Đạt 99%', color: 'var(--green)' };
    case 'failed':
      return { label: '✕ Lỗi', color: 'var(--red)' };
    case 'cancelled':
      return { label: '⏹ Đã hủy', color: 'var(--muted)' };
    default:
      return { label: status || 'draft', color: 'var(--muted)' };
  }
}

const state = {
  playbooks: [],
  toolchain: null,
  verifiedGateways: [],
  missions: [],
  selectedMissionId: null,
  selectedDetail: null,
  activeTab: 'overview',
  obligationFilter: 'all',
  launcherCollapsed: null, // null = auto (collapsed when missions exist, expanded when empty)
  advancedOpen: false,
  archOpen: false,
  pollTimer: null,
  refresh: null,
  rootEl: null,
  onMutated: null,
};

export function stopMissionControlPolling() {
  state.refresh?.abort();
  state.refresh = null;
  state.rootEl = null;
  if (state.pollTimer) {
    clearTimeout(state.pollTimer);
    state.pollTimer = null;
  }
}

function isCpVisible() {
  return Boolean(document.getElementById('page-control-plane')?.classList.contains('active'));
}

function scheduleMissionPoll() {
  clearTimeout(state.pollTimer);
  if (!isCpVisible() || !state.rootEl || !state.rootEl.isConnected) return;
  const hasRunning = state.missions.some((m) =>
    ['preflight', 'org_provisioning', 'running', 'consensus_review'].includes(m.status) || m.worker_active
  );
  const delay = hasRunning ? 4000 : 12000;
  state.pollTimer = setTimeout(async () => {
    if (!isCpVisible() || document.hidden || !state.rootEl?.isConnected) {
      scheduleMissionPoll();
      return;
    }
    const activeTag = document.activeElement?.tagName?.toLowerCase();
    if (activeTag === 'input' || activeTag === 'textarea' || activeTag === 'select') {
      scheduleMissionPoll();
      return;
    }
    if (!state.refresh) await refreshMissionData({ quiet: true });
    scheduleMissionPoll();
  }, delay);
}

let _mcPlaybooksLoaded = false;
let _mcLastRenderSig = '';

async function refreshMissionData({ quiet = false, forcePlaybooks = false } = {}) {
  if (!state.rootEl?.isConnected) return;
  state.refresh?.abort();
  const controller = new AbortController();
  state.refresh = controller;
  const { signal } = controller;
  try {
    const needPlaybooks = forcePlaybooks || !_mcPlaybooksLoaded || !state.playbooks.length;
    const [pbR, listR] = await Promise.all([
      needPlaybooks ? mcApi('/api/missions/playbooks', { signal }) : Promise.resolve({ data: null }),
      mcApi('/api/missions?limit=30', { signal }),
    ]);
    if (signal.aborted || !state.rootEl?.isConnected) return;
    if (pbR.data?.ok) {
      state.playbooks = pbR.data.playbooks || [];
      state.toolchain = pbR.data.toolchain || null;
      state.verifiedGateways = pbR.data.verified_gateways || [];
      state.supportsProjectAI = pbR.data.supports_project_ai === true;
      _mcPlaybooksLoaded = true;
    }
    if (listR.data?.ok) {
      state.missions = listR.data.missions || [];
    }
    if (state.missions.length) {
      const stillExists = state.missions.some((m) => m.id === state.selectedMissionId);
      if (!stillExists) {
        state.selectedMissionId = state.missions[0].id;
      }
      const id = state.selectedMissionId;
      const detR = await mcApi(`/api/missions/${encodeURIComponent(id)}`, { signal });
      if (signal.aborted || !state.rootEl?.isConnected || state.selectedMissionId !== id) return;
      state.selectedDetail = detR.data?.ok ? detR.data : null;
    } else {
      state.selectedMissionId = null;
      state.selectedDetail = null;
    }
    const sig = JSON.stringify([
      state.selectedMissionId,
      state.missions.map((m) => [m.id, m.status, m.updated_at, m.iteration_count, m.current_overall_parity, m.worker_active]),
      state.selectedDetail?.mission?.updated_at || '',
      state.selectedDetail?.events?.length || 0,
      state.selectedDetail?.resource_requests?.length || 0,
      state.selectedDetail?.iterations?.length || 0,
    ]);
    if (quiet && sig === _mcLastRenderSig && state.rootEl && state.rootEl.childElementCount > 0) {
      return;
    }
    _mcLastRenderSig = sig;
    render();
  } catch (err) {
    if (!signal.aborted && !quiet && state.rootEl?.isConnected) {
      state.rootEl.innerHTML = `<div class="card" style="color:var(--red)">❌ Không tải được Mission Control: ${esc(err.message)}</div>`;
    }
  } finally {
    if (state.refresh === controller) state.refresh = null;
  }
}

function renderToolchainSummary(tc, gateways) {
  const tools = tc?.tools || {};
  const bb = tools.blackbox_login || tc?.blackbox_login || {};
  const checks = [
    { label: 'Blackbox Login', ok: Boolean(bb?.installed), ver: '' },
    ...['REA', 'Perfectclone', 'Dittu'].map((label) => {
      const tool = tools[label.toLowerCase()];
      return { label: tool?.blocked ? label + ' (bị chặn)' : label, ok: tool?.installed && !tool?.blocked, ver: tool?.version || '' };
    }),
  ];
  const readyCount = checks.filter((c) => c.ok).length;
  const missing = checks.filter((c) => !c.ok);
  const tooltip = checks.map((c) => `${c.ok ? '✓' : '✕'} ${c.label}${c.ver ? ' ' + c.ver : ''}`).join(' · ');
  const gwCount = (gateways || []).length;

  return `
    <div class="mc-tool-pills">
      <span class="mc-tool-pill ${missing.length === 0 ? 'is-ok' : 'is-warn'}" title="${esc(tooltip)}">
        ${missing.length === 0 ? `✓ Toolchain ${readyCount}/${checks.length}` : `⚠ Chưa sẵn sàng: ${missing.map((m) => m.label).join(', ')}`}
      </span>
      <span class="mc-tool-pill ${gwCount > 0 ? 'is-ok' : 'is-warn'}">${gwCount} Gateway${gwCount === 1 ? '' : 's'}</span>
    </div>
  `;
}

function renderLauncherHtml() {
  const profiles = state.toolchain?.chrome_profiles || [];
  const bbInfo = state.toolchain?.blackbox_login || state.toolchain?.tools?.blackbox_login || {};
  const defaultGmailPlaceholder = bbInfo.default_email_base || 'Tự dò Gmail (OAuth/OTP)';
  const defaultProfileLabel = state.toolchain?.default_chrome_profile || bbInfo.default_profile || 'shared';
  const profileOpts = [
    `<option value="auto">Mặc định (${esc(defaultProfileLabel)})</option>`,
    ...profiles.map((p) => `<option value="${esc(p.name)}">${esc(p.name)} (:${esc(p.debug_port || 9222)})</option>`),
  ].join('');
  const collapsed = state.launcherCollapsed === null
    ? state.missions.length > 0
    : Boolean(state.launcherCollapsed && state.missions.length > 0);
  const activeCount = state.missions.filter((m) => ['preflight', 'org_provisioning', 'running', 'consensus_review'].includes(m.status)).length;

  return `
    <div class="mc-launcher ${collapsed ? 'is-collapsed' : ''}">
      <div class="mc-launcher-head">
        <div class="mc-launcher-left">
          <h3 class="mc-launcher-title-text">Mission Control</h3>
          <span class="kz-pill ${activeCount > 0 ? 'is-accent' : ''}">${state.missions.length} mission${activeCount > 0 ? ` · ${activeCount} đang chạy` : ''}</span>
          ${renderToolchainSummary(state.toolchain, state.verifiedGateways)}
        </div>
        <div class="mc-launcher-right">
          ${state.missions.length ? `<button type="button" class="btn btn-xs ${collapsed ? 'btn-primary' : ''}" id="mc-toggle-launcher">${collapsed ? '+ Mission mới' : 'Thu gọn'}</button>` : ''}
        </div>
      </div>

      ${collapsed ? '' : `
        <form id="mc-create-form" class="mc-create-form">
          <div class="mc-launch-form">
            <input id="mc-target-url" type="url" class="input-dark" required aria-label="URL website đích" placeholder="Dán URL website đích (vd: https://app.example.com)..." autocomplete="off" />
            <input id="mc-title" type="text" class="input-dark" aria-label="Tên mission" placeholder="Tên mission (tùy chọn)" autocomplete="off" />
            <input id="mc-preview-subdomain" type="text" class="input-dark mono" aria-label="Tên miền preview (tùy chọn)" placeholder="Subdomain (tự sinh p-…-mã)" title="Tùy chọn: để trống sẽ tự sinh p-&lt;slug&gt;-&lt;mã&gt;.mexxai.com; nhập tên (vd: shop) sẽ gắn p-shop-&lt;mã&gt;.mexxai.com. Chỉ publish khi bạn bấm Build &amp; Deploy." autocomplete="off" />
            <button type="submit" class="btn btn-primary mc-launch-btn" id="mc-launch-submit">Quét &amp; Chạy</button>
          </div>

          <details class="mc-adv-opts" id="mc-adv-opts" ${state.advancedOpen ? 'open' : ''}>
            <summary class="mc-adv-summary">
              <span>Tùy chọn nâng cao</span>
              <span class="mono mc-adv-preview">Auto-Login · 100 vòng · 7 ngày · Parity 99% · Đồng thuận 80% ▾</span>
            </summary>
            <div class="mc-launch-opts">
              <label class="mc-opt-group">
                <span>Đăng nhập:</span>
                <select id="mc-auth-mode" class="input-dark">
                  <option value="auto" selected>Tự động (Session → OTP → Google)</option>
                  <option value="google">Google / Gmail OAuth</option>
                  <option value="email">Email + Gmail OTP</option>
                  <option value="manual">Thủ công (chờ đăng nhập)</option>
                </select>
              </label>
              <label class="mc-opt-group">
                <span>Gmail:</span>
                <input id="mc-gmail-account" type="email" class="input-dark" placeholder="${esc(defaultGmailPlaceholder)}" style="width:168px" autocomplete="off" />
              </label>
              <label class="mc-opt-group">
                <input id="mc-docker-trials" type="checkbox" checked />
                <span>Thử API trong Docker</span>
              </label>
              ${state.supportsProjectAI ? `<label class="mc-opt-group">
                <input id="mc-project-ai" type="checkbox" />
                <span>Kiểm thử AI qua Factory (tối đa 6 yêu cầu mỗi phiên, có thể tính phí)</span>
              </label>` : ''}
              <label class="mc-opt-group">
                <input id="mc-evaluate-updates" type="checkbox" />
                <span>Thử commit mới do Kaizen phát hiện</span>
              </label>
              <label class="mc-opt-group">
                <span>Backend</span>
                <select id="mc-backend-strategy" class="input-dark">
                  <option value="auto" selected>Tự động theo độ phức tạp</option>
                  <option value="reuse">Ưu tiên tìm repo</option>
                  <option value="custom">Tự xây, bỏ qua tìm kiếm</option>
                </select>
              </label>
              <label class="mc-opt-group">
                <span>Thời hạn:</span>
                <select id="mc-horizon" class="input-dark">
                  <option value="168" selected>7 ngày (168h)</option>
                  <option value="72">3 ngày (72h)</option>
                  <option value="24">24 giờ</option>
                  <option value="336">14 ngày (336h)</option>
                </select>
              </label>
              <label class="mc-opt-group">
                <span>Chrome:</span>
                <select id="mc-chrome-profile" class="input-dark">${profileOpts}</select>
              </label>
              <label class="mc-opt-group">
                <span>Parity:</span>
                <input id="mc-target-parity" type="number" class="input-dark" min="80" max="100" step="0.5" value="99" style="width:58px" />%
              </label>
              <label class="mc-opt-group">
                <span>Đồng thuận:</span>
                <input id="mc-consensus" type="number" class="input-dark" min="51" max="99" step="1" value="80" style="width:54px" />%
              </label>
            </div>
          </details>
        </form>
      `}
    </div>
  `;
}

function renderMissionStripHtml() {
  if (!state.missions.length) {
    return '';
  }
  // Skip redundant single-tile switcher when only 1 mission exists (already shown in Detail card).
  if (state.missions.length === 1) {
    return '';
  }
  return `
    <div class="mc-mission-strip">
      ${state.missions.map((m) => {
        const st = missionStatusMeta(m.status);
        const sel = m.id === state.selectedMissionId;
        const pct = Math.max(0, Math.min(100, Number(m.current_overall_parity || 0)));
        const target = Number(m.target_parity_pct || 99);
        const blocked = Number(m.blocking_requests_count || 0) > 0;
        return `
          <div class="mc-mission-tile ${sel ? 'is-selected' : ''} ${blocked ? 'is-blocked' : ''}" data-mc-select="${esc(m.id)}">
            <div class="mc-tile-head">
              <div class="mc-tile-title" title="${esc(m.title)}">${esc(m.title)}</div>
              ${pill(st.label, st.color)}
            </div>
            <div class="mc-tile-url mono" title="${esc(m.resolved_url || m.target_url)}">${esc(m.resolved_url || m.target_url)}</div>
            <div class="mc-progress-track" title="Parity: ${pct.toFixed(1)}% / ${target}%">
              <div class="mc-progress-fill" style="width:${pct}%"></div>
              <div class="mc-progress-marker" style="left:${Math.min(99, target)}%"></div>
            </div>
            <div class="mc-tile-foot mono">
              <span>Vòng #${m.iteration_count || 0} · ${pct.toFixed(1)}%/${target}%</span>
              <span>${m.clean_room_verified ? 'Clean' : '⚠ Origin'} · ${m.agent_count || 0} AI</span>
            </div>
          </div>
        `;
      }).join('')}
    </div>
  `;
}

function hasPendingAuthRequest(detail) {
  const reqs = detail?.resource_requests || [];
  return reqs.some((r) => r.status === 'pending' && (r.kind === 'chrome_login' || r.kind === 'captcha_handoff'));
}

function renderPreflightBannerHtml(detail) {
  const m = detail.mission || {};
  const pf = m.preflight || {};
  const bbQueued = Boolean(pf.blackbox_login_queued && m.status === 'preflight');
  const reqs = detail.resource_requests || [];
  const pendingBlocking = reqs.filter((r) => r.severity === 'blocking' && r.status === 'pending');
  const pendingOpt = reqs.filter((r) => r.severity !== 'blocking' && r.status === 'pending');

  // Hide completely when there is nothing running or awaiting operator confirmation.
  if (!bbQueued && !pendingBlocking.length && !pendingOpt.length) return '';

  const headline = bbQueued
    ? `Đang chạy Blackbox Auto-Login trên Chrome (${esc(m.chrome_profile || 'web-qa')})...`
    : `Cần xác nhận ${pendingBlocking.length + pendingOpt.length} mục Preflight để chạy tự động`;

  return `
    <div class="mc-preflight-box ${pendingBlocking.length && !bbQueued ? '' : 'is-clear'}">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <strong style="font-size:12px">${headline}</strong>
      </div>

      ${!bbQueued ? [...pendingBlocking, ...pendingOpt].map((r) => {
        const isAuthReq = r.kind === 'chrome_login' || r.kind === 'captcha_handoff';
        return `
        <div class="mc-req-row">
          <div class="mc-req-main">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              ${pill(r.severity === 'blocking' ? 'BẮT BUỘC' : 'TÙY CHỌN', r.severity === 'blocking' ? 'var(--yellow)' : 'var(--muted)')}
              <strong style="font-size:12px">${esc(r.title)}</strong>
            </div>
            <div style="font-size:11.5px;color:var(--muted)">${esc(r.description)}</div>
            ${r.instructions ? `<div class="mc-req-instructions">${esc(r.instructions)}</div>` : ''}
          </div>
          <div class="mc-req-actions">
            ${isAuthReq ? `<button type="button" class="btn btn-xs btn-primary" data-mc-blackbox-login="${esc(r.chrome_profile || m.chrome_profile || '')}" ${m.worker_active ? 'disabled' : ''}>Tự đăng nhập Blackbox</button>` : ''}
            ${r.chrome_profile ? `<button type="button" class="btn btn-xs" data-mc-open-chrome="${esc(r.chrome_profile)}" data-mc-chrome-url="${esc(r.target_url || '')}">Mở Chrome (${esc(r.chrome_profile)})</button>` : ''}
            <button type="button" class="btn btn-xs ${isAuthReq ? '' : 'btn-primary'}" data-mc-fulfill="${esc(r.id)}">Đã sẵn sàng</button>
            ${r.severity !== 'blocking' ? `<button type="button" class="btn btn-xs" data-mc-dismiss="${esc(r.id)}">Bỏ qua</button>` : ''}
          </div>
        </div>
      `;
      }).join('') : ''}
    </div>
  `;
}

function renderBackendDecision(plan) {
  if (!plan) return '';
  const reasons = {
    no_obligations:'chưa có nghiệp vụ cần thử', budget_exhausted:'hết thời gian khảo sát',
    integration_cost_or_limit:'chi phí tích hợp cao', disabled: 'đã tắt tìm kiếm', no_backend: 'không cần backend', simple_site: 'website đơn giản',
    no_candidates: 'không tìm thấy repo', no_verified_fit: 'chưa có module đáp ứng kiểm thử',
    no_eligible_repo: 'không có repo đủ điều kiện', discovery_failed: 'khảo sát gặp lỗi',
  };
  const runtimes = {node:'Node', go:'Go', java:'Java', fastapi:'FastAPI', django:'Django'};
  const strategies = {custom:'Tự xây', hybrid:'Kết hợp', reuse:'Tái sử dụng', multi_repo:'Nhiều repo'};
  const roles = {champion:'Được chọn',fallback:'Dự phòng'};
  const trial = plan.collection_trial;
  const candidates = plan.candidates || [];
  const selected = plan.selected || [];
  const topics = {brand_profile:'Thương hiệu',library_item:'Thư viện',media_asset:'Kho ảnh',content_plan:'Kế hoạch AI',crm_lead:'CRM',chatbot_reply:'Chatbot',content_schedule:'Lịch nội dung',ai_turn:'Chat AI', site_audit:'Đo website', tracking:'Tracking', social_oauth:'OAuth mạng xã hội', automation_effect:'Worker tự động hóa'};
  const refs = candidates.filter(r => r.reference_for && r.decision === 'reference');
  const repoLink = r => /^[\w.-]+\/[\w.-]+$/.test(r.repo) && /^[a-f0-9]{40}$/.test(r.sha)
    ? `<a href="https://github.com/${esc(r.repo)}/tree/${r.sha}" target="_blank" rel="noopener noreferrer">${esc(r.repo)}@${r.sha.slice(0,8)}</a>`
    : esc(r.repo);
  const label = selected.length ? 'Đã chọn ' + selected.length + ' repo' : 'Tự xây · ' + (reasons[plan.reason] || plan.reason);
  return `<div style="margin-top:8px;font-size:12px;line-height:1.6;overflow-wrap:anywhere">
    ${plan.mode === 'isolated_replay' ? '<strong>Chạy thử trên bản khảo sát đã lưu · chưa áp dụng vào dự án</strong><br>' : ''}
    <strong>Backend</strong> · ${esc(label)}
    ${plan.terms?.length ? '<div>GitHub · ' + esc(plan.terms.join(', ')) + '</div>' : ''}
    ${refs.length ? '<div><strong>Tham khảo kiến trúc · chưa duyệt nhập mã</strong></div>' : ''}
    ${refs.map(r => `<div>${esc((r.reference_flows || [r.reference_for]).map(key => topics[key] || key).join(', '))} · ${repoLink(r)} · ${esc(r.license)}</div>`).join('')}
    ${trial ? `<div>API tự xây · ${esc(trial.path)} · Docker và PostgreSQL · ${trial.passed ?
      Number(trial.cases) + ' ca đạt, đã kiểm tra sau khởi động lại' : 'chưa đạt'} · ${esc((trial.attempts || []).join(', '))}
      · Cần kiểm tra tích hợp riêng</div>` : ''}
    ${plan.fixture?.http ? '<div>API mẫu trong sandbox · ' + (plan.fixture.http.passed ? Number(plan.fixture.http.cases) + ' ca đạt' : 'chưa đạt') + '</div>' : ''}
    ${plan.estimate ? `<div>Điểm công sức ước tính · Tự xây ${Number(plan.estimate.build)} · Tích hợp ${Number(plan.estimate.reuse)} · Đã thử ${Number(plan.covered_count)}/${Number(plan.required_count)} yêu cầu</div>` : ''}
    ${plan.planning_ms != null ? `<div>Khảo sát ${(Number(plan.planning_ms)/1000).toFixed(1)} giây · ${plan.contract_tokens ? Number(plan.contract_tokens) + ' token thiết kế ca thử' : 'Chưa có số token'}${plan.verify_rounds ? ' · Đã tích hợp ' + Number(plan.integrated_count) + '/' + Number(plan.required_count) + ' yêu cầu · ' + Number(plan.failed_rounds) + ' lượt kiểm tra lỗi' : ''}</div>` : ''}
    ${plan.strategies ? `<details><summary>${esc(strategies[plan.strategy] || 'Tự xây')} · ${Number(plan.trials)} lượt thử · ${Number(plan.skipped)} lượt bỏ qua · ${Number(plan.cache_hits || 0)} lượt dùng lại kết quả</summary>
      <table style="width:100%;text-align:left"><thead><tr><th>Phương án</th><th>Đáp ứng</th><th>Điểm công sức</th></tr></thead>
      <tbody>${Object.entries(plan.strategies).map(([key,s]) => `<tr><td>${esc(strategies[key] || key)}</td><td>${Number(s.covered)}/${Number(plan.required_count)}</td><td>${Number(s.effort)}</td></tr>`).join('')}</tbody></table>
      ${Object.entries(plan.capabilities || {}).map(([key,source]) => `<div>${esc(key)} · ${esc(source === 'custom' ? 'Tự xây' : source)}</div>`).join('')}</details>` : ''}
    ${selected.map(item => `<div><code>${esc(item.repo)}@${esc(item.sha.slice(0, 8))}</code> · ${esc((item.benchmarks || []).map(b => b.obligation).join(', '))}
      · ${esc(item.license)} · ${Number(item.score)}/100 · ${item.integrated ? 'Đã tích hợp' : item.fallback ? 'Đã chuyển sang tự xây' : 'Chờ tích hợp'}</div>`).join('')}
    ${selected.filter(item => item.service).map(item => `<details><summary>Docker · ${esc(item.repo)} · ${esc(runtimes[item.service.runtime] || 'Node')}${item.service.postgres ? ' + PostgreSQL' : ''}${item.service.redis ? ' + Redis' : ''} · ${Number(item.benchmarks[0].cases)} ca đạt</summary>
      ${item.benchmarks[0].browser_verified ? '<div>Playwright đã kiểm thử trình duyệt mẫu và API</div>' : ''}
      <div>${esc(item.benchmarks[0].routes.join(' · '))}</div>
      <div>${esc(item.benchmarks[0].columns.join(', '))}</div>
      ${item.benchmarks[0].relations?.length ? `<div>Khóa ngoại · ${esc(item.benchmarks[0].relations.join(' · '))}</div>` : ''}
      ${item.benchmarks[0].proposed_columns?.length ? `<div>Cột đề xuất · ${esc(item.benchmarks[0].proposed_columns.join(', '))}</div>` : ''}
      <div>${item.benchmarks[0].rollback_verified ? 'Đã thử migration và hoàn tác · ' : ''}${item.replay?.passed ? 'Đã kiểm thử lại adapter · ' : ''}${esc((item.benchmarks[0].memory_samples || []).join(' · '))}</div>
      <div>${Object.entries(item.benchmarks[0].field_map || {}).map(([field, column]) => esc(field) + ' = ' + esc(column)).join(' · ')}</div></details>`).join('')}
    ${candidates.length ? `<details><summary>Đánh giá ${candidates.length} repo</summary>
      ${candidates.map(item => `<div>${esc(item.repo)} · ${esc(item.reason || item.decision || '')} ${item.resource_id ? '· Auto-Select' : ''}
        ${item.history ? '· Đã dùng ' + Number(item.history.successes) + ' lần · Tự xây lại ' + Number(item.history.fallbacks) + ' lần' : ''}
        ${item.history?.upstream === 'review' ? '· Có thay đổi upstream' : ''}
        ${item.role ? esc(roles[item.role]) : ''} ${item.revision ? esc(item.revision) + ' ' + esc(item.sha.slice(0,8)) : ''}
        ${item.rank_score != null ? '· Xếp hạng ' + Number(item.rank_score) + '/100 · ' + Number(item.trial_ms) + ' ms · ' + Number(item.file_count) + ' tệp' : item.score ? Number(item.score) + '/100' : ''}</div>`).join('')}</details>` : ''}
    ${plan.errors?.length ? `<div>Khảo sát gặp lỗi · ${esc(plan.errors.join(', '))}</div>` : ''}
  </div>`;
}

function renderPhaseStepperHtml(detail) {
  const phases = detail.playbook?.phases || [
    { key: 'preflight', label: 'Preflight' },
    { key: 'discovery_rea', label: 'REA' },
    { key: 'org_bootstrap', label: 'Tổ chức AI' },
    { key: 'architecture_spec', label: 'Spec' },
    { key: 'build_loop', label: 'Xây dựng' },
    { key: 'verify_compare', label: 'Đối chiếu' },
    { key: 'consensus_gate', label: 'Đồng thuận' },
    { key: 'release_ready', label: 'Phát hành' },
  ];
  const cur = detail.mission.current_phase;
  const curIdx = Math.max(0, phases.findIndex((p) => p.key === cur));
  const isDoneAll = detail.mission.status === 'completed';

  return `
    <div class="mc-stepper" aria-label="Tiến độ các pha">
      ${phases.map((p, idx) => {
        const cls = isDoneAll || idx < curIdx ? 'is-done' : (idx === curIdx ? 'is-active' : '');
        const icon = isDoneAll || idx < curIdx ? '✓' : (idx === curIdx ? '●' : String(idx + 1));
        return `
          <div class="mc-step ${cls}" title="P${idx + 1}: ${esc(p.label)}">
            <span class="mc-step-idx mono">${icon}</span>
            <span class="mc-step-lbl">${esc(p.label)}</span>
          </div>
        `;
      }).join('')}
    </div>
  `;
}

function buildFallbackPreviewSub(m) {
  const base = String(m.project_slug || 'app')
    .replace(/-clone$/i, '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .replace(/-{2,}/g, '-')
    .slice(0, 24)
    .replace(/-+$/g, '') || 'app';
  const code = String(m.id || '').toLowerCase().replace(/[^a-z0-9]/g, '').slice(-5) || '00001';
  return `p-${base}-${code.padStart(5, '0')}`;
}

function renderDeploymentBarHtml(detail) {
  const m = detail.mission;
  const dep = (m.summary && m.summary.deployment) || null;
  const reservedSub = String(m.config?.preview_subdomain || '').trim();
  const defaultSub = (dep && dep.subdomain) || reservedSub || buildFallbackPreviewSub(m);
  const showBar = m.status === 'completed' || Number(m.iteration_count || 0) >= 1 || Boolean(dep);
  if (!showBar) return '';
  const modeLabel = dep?.routing_mode === 'preview_router'
    ? `Wildcard Router (:${dep.router_port || 3458})`
    : (dep?.routing_mode === 'cloudflared_tunnel' ? 'Cloudflare Tunnel' : (dep?.tunnel_attached ? 'Cloudflare Tunnel' : 'Local'));

  return `
    <div class="mc-deploy-bar" style="border-color:${dep?.url ? (dep.healthy ? 'rgba(56,193,114,.38)' : 'rgba(224,168,53,.5)') : 'var(--border)'}">
      <div class="mc-deploy-info">
        <strong style="font-size:12px">
          ${dep?.url
            ? `${dep.healthy ? 'Live Preview' : '⚠️ Live Preview cần kiểm tra'} · <a href="${esc(dep.url)}" target="_blank" rel="noopener noreferrer" style="color:${dep.healthy ? 'var(--green)' : 'var(--yellow,#d29922)'};text-decoration:underline">${esc(dep.url)}</a>`
            : `Live Preview · ${esc(defaultSub)}.mexxai.com <span style="font-weight:400;color:var(--muted)">(${reservedSub ? 'đã đặt chỗ · ' : ''}chưa publish)</span>`}
        </strong>
        <div class="mono" style="font-size:11px;color:var(--muted);margin-top:2px">
          ${dep?.url
            ? `Local: ${esc(dep.local_url || '')} · Port ${esc(dep.port || '')} · ${esc(modeLabel)} · ${dep.healthy ? '✓ Healthy' : (dep.health_error ? `⚠️ ${esc(dep.health_error)}` : '⚠️ Check logs')}`
            : 'Chỉ publish khi bấm Build & Deploy. Tên miền p-&lt;tên&gt;-&lt;mã&gt; định tuyến qua Wildcard Router (không sửa Cloudflare Tunnel).'}
        </div>
      </div>
      <form id="mc-deploy-form" style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
        <div style="display:flex;align-items:center;gap:3px">
          <input id="mc-deploy-subdomain" type="text" class="input-dark mono" value="${esc(defaultSub)}" placeholder="vd: p-shop-7x2km" style="width:190px;font-size:11.5px;padding:4px 7px" />
          <span class="mono" style="font-size:11px;color:var(--muted)">.mexxai.com</span>
        </div>
        <button type="submit" class="btn btn-xs btn-primary" id="mc-deploy-btn">
          ${dep?.url ? 'Rebuild &amp; Deploy' : 'Build &amp; Deploy'}
        </button>
        ${dep?.url ? `<a href="${esc(dep.url)}" target="_blank" rel="noopener noreferrer" class="btn btn-xs" style="border-color:rgba(56,193,114,.45);color:var(--green)">Mở Web ↗</a>` : ''}
      </form>
    </div>
  `;
}

function renderTabOverviewHtml(detail) {
  const m = detail.mission;
  const sum = m.summary || {};
  const pf = m.preflight || {};
  const target = Number(m.target_parity_pct || 99);
  const overall = Number(m.current_overall_parity || 0);
  const last = detail.iterations?.find(it => ['approved', 'rejected'].includes(it.status));
  const checks = last?.artifacts?.checks || {};
  const expected = (sum.backend_flows || detail.backend_replay?.backend_flows || []).filter(k => !['duration','browser_tracking','browser_tasks'].includes(k));
  const confirmedFlows = expected.filter(k => checks.flow_passed?.[k] === true && checks.probes?.[k] === 'pass').length;
  const contracts = m.config?.acceptance_spec?.requires_backend === false ? {} : sum.discovery?.response_contracts || {};
  const expectedReads = Object.keys(contracts);
  const needsIdentity = expected.length > 0 && (sum.blackbox_auth || pf.blackbox_login)?.authenticated === true;
  const missingConsent = (sum.backend_flows || []).includes('browser_tracking') && checks.browser_tracking !== 'pass';
  const missingTasks = (sum.backend_flows || []).includes('browser_tasks') && checks.browser_tasks !== 'pass';
  const failedBackend = missingTasks || missingConsent || (needsIdentity && checks.identity !== 'pass') || confirmedFlows < expected.length ||
    expectedReads.some(k => checks.response_contracts?.[k] !== 'pass');
  const unconfirmed = last?.artifacts?.fast_gate_failed || (last?.e2e_total > 0 && !last.e2e_passed);
  const funcPct = Number(m.current_functional_parity || 0);
  const uxPct = Number(m.current_ux_parity || 0);
  const reaCov = Number(m.rea_coverage_pct || 0);
  const topGaps = Array.isArray(sum.top_gaps) ? sum.top_gaps : (detail.iterations?.[0]?.gaps) || [];
  const residualNotes = Array.isArray(sum.residual_notes) ? sum.residual_notes : [];

  const ra = sum.reality_audit || null;
  const raBanner = ra && !ra.passed
    ? `<div class="mc-preflight-box" style="margin-bottom:10px">
         <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
           <strong style="font-size:12px">Reality Audit: Còn ${(ra.missing_capabilities || []).length} tính năng chưa hoàn thiện (khóa trần ≤ ${Number(ra.score_cap_pct || 90).toFixed(1)}%)</strong>
           <button type="button" class="btn btn-xs btn-primary" id="mc-banner-reaudit-rerun">Chạy lại lên 99%</button>
         </div>
         <div style="display:flex;gap:5px;flex-wrap:wrap">
           ${(ra.missing_capabilities || []).map((c) => `<span class="mc-tool-pill is-warn" title="${esc(c.hint || c.title)}">${esc(c.key)}</span>`).join('')}
         </div>
       </div>`
    : '';

  return `
    ${renderDeploymentBarHtml(detail)}
    ${raBanner}
    ${expected.length ? `<p>Luồng backend đã xác minh · ${confirmedFlows}/${expected.length}</p>` : ''}
    ${failedBackend ? '<p style="color:var(--yellow)">Chưa đủ bằng chứng backend. Điểm tổng thể chỉ để tham khảo.</p>' : ''}
    ${checks.browser_tasks ? '<p>Chat trên điện thoại · ' + (checks.browser_tasks === 'pass' ? 'Hai lượt và lịch sử sau tải lại đã qua' : 'Chưa đạt · ' + esc(checks.browser_tasks)) + '</p>' : ''}
    ${checks.browser_tracking ? '<p>Thẻ theo dõi trên trình duyệt · ' + (checks.browser_tracking === 'pass' ? 'Đã kiểm tra đồng ý, từ chối và đếm phiên' : 'Chưa đạt · ' + esc(checks.browser_tracking)) + '</p>' : ''}
    ${sum.docker_probe ? '<p>Kiểm thử Docker · ' + (sum.docker_probe.passed ? 'API và PostgreSQL đã qua' : 'Chưa đạt · ' + esc(sum.docker_probe.reason)) + '</p>' : ''}
    ${m.config?.project_ai ? '<p>AI ứng dụng · ' + Number(last?.artifacts?.checks?.ai_calls || 0) + ' phản hồi qua Factory trong vòng gần nhất · ' + esc(String(last?.artifacts?.checks?.ai_provider_tokens ?? 'chưa rõ')) + ' token</p>' : ''}
    ${needsIdentity || checks.identity ? `<span class="mc-tool-pill ${checks.identity === 'pass' ? '' : 'is-warn'}">Phiên tài khoản · ${checks.identity === 'pass' ? 'Đã xác minh' : esc(checks.identity || 'Chưa kiểm tra')}</span>` : ''}
    ${Object.entries(last?.artifacts?.checks?.probes || {}).map(([key, result]) => {
      const confirmed = last.artifacts.checks.flow_passed?.[key] === true;
      const label = confirmed ? 'Đã xác minh' : result === 'pass' ? 'Đã qua API, chờ nghiệm thu' :
        ({needs_auth: 'Chờ cấp quyền', needs_ai: 'Chờ cấp AI', needs_ai_budget: 'Thiếu lượt AI'})[result] || result;
      return `<span class="mc-tool-pill ${confirmed ? '' : 'is-warn'}">${esc(key)} · ${esc(label)}</span>`;
    }).join(' ')}
    ${[...new Set([...expectedReads, ...Object.keys(checks.response_contracts || {})])].map(path => {
      const result = checks.response_contracts?.[path] || 'not_checked';
      const write = !!contracts[path]?.create;
      const methods = [write ? 'POST + GET' : 'GET', ...(contracts[path]?.patch ? ['PATCH'] : []),
        ...(contracts[path]?.delete ? ['DELETE'] : [])].join(' + ');
      const label = ({pass: contracts[path]?.patch || contracts[path]?.delete ? 'Đã đối chiếu thay đổi qua API và SQLite' : write ? 'Đã tạo và đọc lại qua API và SQLite' :
          (contracts[path]?.transport_only || contracts[path]?.empty_sample) ? 'HTTP JSON và kiểm thử nghiệp vụ đã qua' : 'Đúng cấu trúc JSON',
        needs_behavior_check: 'Thiếu kiểm thử nghiệp vụ', page_size_ignored: 'Sai kích thước trang',
        page_position_ignored: 'Sai vị trí trang', search_filter_ignored: 'Lọc tìm kiếm chưa đúng',
        needs_search_samples: 'Cần hai tên khác nhau để kiểm tra tìm kiếm',
        tenant_isolation_unverified: 'Chưa xác minh cách ly tài khoản',
        needs_test_session: 'Thiếu phiên thử', needs_query_context: 'Thiếu tham số thử',
        not_checked: 'Chưa kiểm tra', insufficient_shape: 'Thiếu mẫu dữ liệu',
        create_not_visible: 'Đã gửi nhưng chưa đọc lại được', create_not_persisted: 'Chưa tìm thấy bản ghi trong SQLite'
      })[result] || result;
      return `<span class="mc-tool-pill ${result === 'pass' ? '' : 'is-warn'}">${methods} ${esc(path)} · ${esc(label)}</span>`;
    }).join(' ')}
    ${unconfirmed ? `<p style="color:var(--yellow)">Vòng #${Number(last.iteration_number)} · ${last.artifacts?.fast_gate_failed ? 'Kiểm thử thất bại' : 'E2E 0/' + Number(last.e2e_total)}. Điểm hiển thị chưa được xác nhận lại.</p>` : ''}
    <div class="mc-parity-strip">
      <div class="mc-parity-cell">
        <div class="mc-parity-label">Tổng thể / ${target}%</div>
        <div class="mc-parity-val" style="color:${overall >= target && !failedBackend && !unconfirmed ? 'var(--green)' : 'var(--accent)'}">${overall.toFixed(2)}%</div>
        <div class="mc-parity-sub mono">Cao nhất đã ghi nhận ${Number(m.best_overall_parity ?? overall).toFixed(2)}%</div>
        <div class="mc-progress-track">
          <div class="mc-progress-fill" style="width:${Math.min(100, overall)}%"></div>
          <div class="mc-progress-marker" style="left:${Math.min(99, target)}%"></div>
        </div>
        <div class="mc-parity-sub mono">Vòng #${m.iteration_count}/${m.max_iterations} · ${m.horizon_hours}h</div>
      </div>
      <div class="mc-parity-cell">
        <div class="mc-parity-label">Chức năng</div>
        <div class="mc-parity-val">${funcPct.toFixed(1)}%</div>
        <div class="mc-progress-track"><div class="mc-progress-fill" style="width:${Math.min(100, funcPct)}%"></div></div>
        <div class="mc-parity-sub mono">Obligations ${m.obligations_verified || 0}/${m.obligations_total || 0}</div>
      </div>
      <div class="mc-parity-cell">
        <div class="mc-parity-label">UX &amp; Pixel</div>
        <div class="mc-parity-val">${uxPct.toFixed(1)}%</div>
        <div class="mc-progress-track"><div class="mc-progress-fill" style="width:${Math.min(100, uxPct)}%"></div></div>
        <div class="mc-parity-sub mono">1440px &amp; 390px</div>
      </div>
      <div class="mc-parity-cell">
        <div class="mc-parity-label">REA &amp; Clean-Room</div>
        <div class="mc-parity-val" style="color:${m.clean_room_verified ? 'var(--green)' : 'var(--red)'}">${m.clean_room_verified ? 'PASS' : 'FAIL'}</div>
        <div class="mc-parity-sub mono">REA ${reaCov.toFixed(1)}% · ${esc(pf.archetype || 'detecting')}</div>
      </div>
    </div>

    <div class="mc-overview-split">
      <div class="mc-split-pane is-brief">
        <div class="kz-col-title" style="margin-bottom:6px">CEO Brief &amp; Kiến trúc</div>
        <div style="font-size:12px;line-height:1.5;color:var(--text)">
          ${esc(sum.ceo_brief || 'CEO sẽ tạo bản kế hoạch tổng thể sau pha Discovery REA.')}
        </div>
        ${renderBackendDecision(sum.backend_reuse || detail.backend_replay)}
        ${last?.artifacts?.checks?.flow_focus ? '<div>Ưu tiên backend · ' + esc(last.artifacts.checks.flow_focus) + ' · ' + esc(last.artifacts.checks.flow_strategy) + '</div>' : ''}
        ${sum.backend_flows?.length ? '<div>Đọc lại DB thử nghiệm · ' + sum.backend_flows.filter(k => k !== 'duration').map(k => esc(k) + (last?.artifacts?.checks?.backend_flows?.[k] === true ? ' đạt' : ' chưa xác minh')).join(' · ') + '</div>' : ''}
        ${sum.architecture_summary ? `
          <details class="mc-arch-fold" id="mc-arch-fold" ${state.archOpen ? 'open' : ''}>
            <summary>Chi tiết kiến trúc ▾</summary>
            <div class="mc-arch-body">${esc(sum.architecture_summary)}</div>
          </details>
        ` : ''}
        ${pf.iframe_url ? `<div style="margin-top:6px;font-size:11px;color:var(--cyan)">Iframe đích: <code class="mono">${esc(pf.iframe_url)}</code></div>` : ''}
        ${m.status === 'completed'
          ? `<form id="mc-reopen-form" class="mc-inline-form mc-pane-foot">
               <input id="mc-reopen-input" type="text" class="input-dark" placeholder="Nhập góp ý UX cần vá để mở lại vòng..." />
               <button type="submit" class="btn btn-xs btn-primary" id="mc-reopen-btn">Mở lại &amp; Vá</button>
             </form>`
          : `<form id="mc-directive-form" class="mc-inline-form mc-pane-foot">
               <input id="mc-directive-input" type="text" class="input-dark" placeholder="Gửi chỉ thị bổ sung cho CEO..." />
               <button type="submit" class="btn btn-xs btn-primary">Gửi CEO</button>
             </form>`}
      </div>

      <div class="mc-split-pane is-gaps">
        <div class="mc-gaps-inner">
          <div class="kz-col-title" style="margin-bottom:6px;flex-shrink:0">
            ${m.status === 'completed' && !topGaps.length
              ? 'Kiểm định phát hành'
              : `Lỗ hổng ưu tiên (${topGaps.length})`}
          </div>
          <div class="mc-gaps-list">
            ${topGaps.length
              ? topGaps.map((g, i) => `<div class="mc-gap-row"><strong class="mono">#${i + 1}</strong> <span>${esc(g)}</span></div>`).join('')
              : (m.status === 'completed'
                  ? '<div style="font-size:12px;color:var(--green)">✓ Sạch 0 lỗi runtime/console/UX · Đạt Release Gate.</div>'
                  : '<div style="font-size:12px;color:var(--muted)">Chưa có gap nào từ hội đồng kiểm chứng.</div>')}
            ${residualNotes.length
              ? `<div class="mc-residual-box">
                   <div style="font-size:11px;color:var(--muted);margin-bottom:3px">Ghi chú phụ (&lt;1% / môi trường ngoài):</div>
                   ${residualNotes.map((n) => `<div style="font-size:11px;color:var(--muted);margin-bottom:2px">• ${esc(n)}</div>`).join('')}
                 </div>`
              : ''}
          </div>
        </div>
      </div>
    </div>
  `;
}

function renderModelBadge(gateway, modelName) {
  const gw = gateway || 'auto';
  const m = String(modelName || '').trim();
  if (!m) {
    return `<span class="mono" style="font-size:10.5px">${esc(gw)}</span>`;
  }
  const low = m.toLowerCase();
  const color = low.includes('carbon')
    ? 'var(--purple, #a371f7)'
    : low.includes('hydrogen')
      ? 'var(--cyan, #39c5cf)'
      : low.includes('neon')
        ? 'var(--accent, #58a6ff)'
        : 'var(--yellow, #d29922)';
  return `<span class="mono" style="font-size:10.5px;display:inline-flex;align-items:center;gap:4px;flex-wrap:wrap">${esc(gw)} <span style="padding:1px 6px;border-radius:999px;border:1px solid ${color};color:${color};font-size:10px;font-weight:600">${esc(m)}</span></span>`;
}

function renderTabOrgHtml(detail) {
  const agents = detail.agents || [];
  const gateways = state.verifiedGateways || [];
  const gwOpts = gateways.map((g) => `<option value="${esc(g.adapter_id)}">${esc(g.adapter_id)}</option>`).join('') || '<option value="codex_local">codex_local</option>';

  return `
    ${agents.length ? `
      <div class="mc-org-grid">
        ${agents.map((a) => `
          <div class="mc-agent-card dept-${esc(a.department)} ${a.status === 'working' ? 'is-working' : ''}">
            <div class="mc-agent-head">
              <div>
                <div class="mc-agent-name">${esc(a.display_name)}</div>
                <div class="mono" style="font-size:10.5px;color:var(--muted)">${esc(a.role_key)} · ${esc(a.department)}</div>
              </div>
              ${pill(a.status === 'working' ? '● Đang làm' : a.status, a.status === 'working' ? 'var(--accent)' : (a.status === 'failed' ? 'var(--red)' : 'var(--muted)'))}
            </div>
            <div class="mc-agent-charter">${esc(a.system_charter)}</div>
            ${a.current_task ? `<div class="mono" style="font-size:10.5px;color:var(--accent)">▶ ${esc(a.current_task)}</div>` : ''}
            <div class="mc-agent-foot mono">
              ${renderModelBadge(a.model_gateway, a.model_name)}
              <span>${a.can_vote ? `Vote ×${a.voting_weight}` : 'Executor'} · ✓${a.tasks_completed || 0}</span>
            </div>
          </div>
        `).join('')}
      </div>
    ` : `
      <div class="kz-empty">Sơ đồ tổ chức AI sẽ được tự sinh sau pha Discovery REA.</div>
    `}

    <form id="mc-spawn-agent-form" class="mc-inline-form" style="margin-top:12px;padding-top:10px;border-top:1px solid var(--border)">
      <input id="mc-ag-role" type="text" class="input-dark" style="flex:0 1 160px" placeholder="role_key" required />
      <input id="mc-ag-name" type="text" class="input-dark" style="flex:0 1 180px" placeholder="Tên vai trò" required />
      <select id="mc-ag-dept" class="input-dark" style="flex:0 1 145px">
        <option value="engineering">engineering</option>
        <option value="verification">verification (Vote)</option>
        <option value="reverse_engineering">reverse_engineering</option>
        <option value="data_synth">data_synth</option>
      </select>
      <select id="mc-ag-gw" class="input-dark" style="flex:0 1 135px">${gwOpts}</select>
      <input id="mc-ag-charter" type="text" class="input-dark" placeholder="Nhiệm vụ chuyên trách..." />
      <button type="submit" class="btn btn-xs btn-primary">+ Tuyển AI</button>
    </form>
  `;
}

function renderTabConsensusHtml(detail) {
  const m = detail.mission;
  const thresh = Number(m.consensus_threshold_pct || 80);
  const votes = detail.consensus_votes || [];
  const latestTally = m.summary?.latest_consensus || m.summary?.spec_consensus || null;
  const score = latestTally ? Number(latestTally.score_pct || 0) : 0;
  const passed = latestTally ? Boolean(latestTally.passed) : false;

  return `
    <div class="mc-quorum-wrap">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <span style="font-size:12px;font-weight:600">Ngưỡng tự duyệt: &gt; ${thresh.toFixed(0)}%</span>
        ${latestTally
          ? pill(`${passed ? '✓ AUTO-APPROVED' : '↻ REVISE'} · ${score.toFixed(1)}%`, passed ? 'var(--green)' : 'var(--yellow)')
          : pill('Chưa biểu quyết', 'var(--muted)')}
      </div>
      <div class="mc-quorum-bar">
        <div class="mc-quorum-fill" style="width:${Math.min(100, score)}%;background:${passed ? 'var(--green)' : 'var(--yellow)'}"></div>
        <div class="mc-quorum-line" style="left:${Math.min(99, thresh)}%">
          <span class="mc-quorum-tag mono">&gt;${thresh.toFixed(0)}%</span>
        </div>
      </div>
    </div>

    <div class="table-wrap">
      <table class="cp-runs-table">
        <thead><tr><th>Vai trò</th><th>Gateway</th><th>Loại</th><th>Phiếu</th><th>Trọng số</th><th>Lập luận</th></tr></thead>
        <tbody>
          ${votes.map((v) => {
            const col = v.vote === 'approve' ? 'var(--green)' : (v.vote === 'reject' ? 'var(--red)' : 'var(--yellow)');
            return `
              <tr>
                <td class="mono" style="font-size:11.5px"><strong>${esc(v.agent_role)}</strong></td>
                <td class="mono" style="font-size:11px;color:var(--muted)">${esc(v.model_gateway || '—')}</td>
                <td><span class="tag">${esc(v.proposal_type)}</span></td>
                <td>${pill(String(v.vote).toUpperCase(), col)}</td>
                <td class="mono" style="font-size:11px">×${Number(v.weight || 1).toFixed(2)} · ${Number(v.confidence_pct || 0).toFixed(0)}%</td>
                <td style="font-size:11.5px;max-width:380px">${esc(v.rationale)}</td>
              </tr>
            `;
          }).join('') || '<tr><td colspan="6" style="text-align:center;color:var(--muted)">Chưa có phiếu biểu quyết nào.</td></tr>'}
        </tbody>
      </table>
    </div>
  `;
}

function scoreHistory(o, field) {
  const current = Number(o[field] || 0);
  const best = Math.max(current, Number(o['best_' + field] || 0));
  return `<td class="mono" style="font-size:11px">${current.toFixed(2)}%<br><span style="color:var(--muted)">${best.toFixed(2)}%</span></td>`;
}

function renderTabObligationsHtml(detail) {
  const obs = detail.obligations || [];
  const cats = ['all', 'clean_room', 'multi_user', 'route', 'user_flow', 'api_contract', 'ux_visual', 'commercial'];
  const filtered = state.obligationFilter === 'all' ? obs : obs.filter((o) => o.category === state.obligationFilter);

  return `
    <div class="cp-history-filters" style="margin-bottom:10px">
      ${cats.map((c) => {
        const cnt = c === 'all' ? obs.length : obs.filter((o) => o.category === c).length;
        if (c !== 'all' && cnt === 0 && state.obligationFilter !== c) return '';
        return `<button type="button" class="cp-filter-btn ${state.obligationFilter === c ? 'active' : ''}" data-mc-ob-filter="${esc(c)}">${esc(c)} (${cnt})</button>`;
      }).join('')}
    </div>
    <div class="table-wrap">
      <table class="cp-runs-table">
        <thead><tr><th>Obligation Key</th><th>Nhóm</th><th>Mô tả</th><th>Trạng thái</th><th>Parity<br>Cao nhất</th><th>1440 px<br>Cao nhất</th><th>390 px<br>Cao nhất</th></tr></thead>
        <tbody>
          ${filtered.map((o) => {
            const uncertain = o.round_e2e_total > 0 && !o.round_e2e_passed;
            const col = o.status === 'verified' ? 'var(--green)' : (o.status === 'implemented' ? 'var(--accent)' : (o.status === 'gap' || o.status === 'blocked' ? 'var(--red)' : 'var(--muted)'));
            return `
              <tr>
                <td class="mono" style="font-size:11px"><strong>${esc(o.obligation_key)}</strong><div style="color:var(--muted);font-size:10px">${esc(o.source_evidence)}</div></td>
                <td><span class="tag">${esc(o.category)}</span></td>
                <td style="font-size:11.5px">${esc(o.title)}</td>
                <td>${uncertain ? pill('E2E 0/' + Number(o.round_e2e_total), 'var(--yellow)') : pill(o.status, col)}
                  ${o.verified_by_iteration ? '<small> #' + Number(o.verified_by_iteration) + '</small>' : ''}</td>
                ${scoreHistory(o, 'parity_score_pct')}
                ${scoreHistory(o, 'desktop_score_pct')}
                ${scoreHistory(o, 'mobile_score_pct')}
              </tr>
            `;
          }).join('') || '<tr><td colspan="7" style="text-align:center;color:var(--muted)">Chưa có obligation nào trong bộ lọc này.</td></tr>'}
        </tbody>
      </table>
    </div>
  `;
}

function renderChecks(c) {
  if (!c) return '';
  const mode = { verify_only: 'Chỉ kiểm chứng', diagnose: 'Tái hiện lỗi lặp', repair: 'Sửa lỗi' }[c.strategy];
  const scope = { full: 'Toàn bộ', affected: Number(c.selected_test_files) + ' tệp liên quan', none: 'Chưa chạy' }[c.unit_test_scope];
  const parts = [mode, scope, c.unit_test_status, c.smoke && 'Smoke ' + c.smoke];
  const g = c.growth;
  if (g?.effective_loc != null) {
    const delta = n => (n > 0 ? '+' : '') + Number(n);
    parts.push(`${delta(g.effective_loc)} dòng, ${delta(g.duplicate_lines_est)} dòng trùng ước tính`,
      `Thư viện ${delta(g.dependency_count)}, dev ${delta(g.dev_dependency_count)}`);
    if (g.review) parts.push('Cần rà soát');
  }
  return `<div style="color:var(--${g?.review ? 'yellow' : 'muted'})">${esc(parts.filter(Boolean).join(' · '))}</div>`;
}

function renderTabTimelineHtml(detail) {
  const iters = detail.iterations || [];
  const events = detail.events || [];
  return `
    <div class="kz-col-title" style="margin-bottom:6px">Các vòng cải thiện (${iters.length})</div>
    <div class="table-wrap" style="margin-bottom:12px">
      <table class="cp-runs-table">
        <thead><tr><th>Vòng</th><th>Mục tiêu</th><th>Parity (Func/UX)</th><th>Clean-Room</th><th>Đồng thuận</th><th>Commit</th></tr></thead>
        <tbody>
          ${iters.map((it) => `
            <tr>
              <td class="mono"><strong>#${it.iteration_number}</strong></td>
              <td style="font-size:11.5px;max-width:320px">${esc(it.objective)}${renderChecks(it.artifacts?.checks)}</td>
              <td class="mono" style="font-size:11.5px"><strong>${Number(it.overall_parity_pct || 0).toFixed(1)}%</strong> (${Number(it.functional_parity_pct || 0).toFixed(0)}/${Number(it.ux_parity_pct || 0).toFixed(0)})</td>
              <td>${pill(it.clean_room_passed ? 'PASS' : 'FAIL', it.clean_room_passed ? 'var(--green)' : 'var(--red)')}</td>
              <td>${pill(`${Number(it.consensus_score_pct || 0).toFixed(1)}%`, it.consensus_passed ? 'var(--green)' : 'var(--yellow)')}</td>
              <td class="mono" style="font-size:11px">${esc(it.artifacts?.commit_sha || '—')}</td>
            </tr>
          `).join('') || '<tr><td colspan="6" style="text-align:center;color:var(--muted)">Chưa chạy vòng cải thiện nào.</td></tr>'}
        </tbody>
      </table>
    </div>

    <div class="kz-col-title" style="margin-bottom:6px">Nhật ký sự kiện (${events.length})</div>
    <div class="mc-event-list">
      ${events.map((ev) => `
        <div class="mc-event-row sev-${esc(ev.severity)}">
          <span class="mono" style="color:var(--muted);flex-shrink:0">${esc(fmtShortTime(ev.created_at))}</span>
          <span class="tag" style="flex-shrink:0">${esc(ev.agent_role)}</span>
          <span style="flex:1">${esc(ev.message)}</span>
        </div>
      `).join('') || '<div class="kz-empty">Chưa có sự kiện nào.</div>'}
    </div>
  `;
}

function renderSelectedMissionHtml() {
  const detail = state.selectedDetail;
  if (!detail?.mission) return '';
  const m = detail.mission;
  const st = missionStatusMeta(m.status);
  const isTerminal = ['completed', 'failed', 'cancelled'].includes(m.status);
  const isPaused = m.status === 'paused';
  const finishingRound = m.current_phase === 'consensus_gate' ||
    (m.current_phase === 'verify_compare' && detail.iterations?.[0]?.status === 'verifying');
  const extendOnResume = !finishingRound && Number(m.iteration_count || 0) >= Number(m.max_iterations || 100);
  const isAwaiting = m.status === 'awaiting_resources';
  const showHeaderAuthBtn = !isTerminal && !hasPendingAuthRequest(detail);
  const raFailed = Boolean(m.summary?.reality_audit && !m.summary.reality_audit.passed);
  const canEnableAI = state.supportsProjectAI &&
    (m.status === 'completed' || (isPaused && m.current_phase === 'build_loop')) &&
    (!m.config?.project_ai || Number(m.config.project_ai_calls || 4) < 6);
  const showHeaderReauditBtn = m.status === 'completed' && !(state.activeTab === 'overview' && raFailed);

  let tabBody = '';
  if (state.activeTab === 'overview') tabBody = renderTabOverviewHtml(detail);
  else if (state.activeTab === 'org') tabBody = renderTabOrgHtml(detail);
  else if (state.activeTab === 'consensus') tabBody = renderTabConsensusHtml(detail);
  else if (state.activeTab === 'obligations') tabBody = renderTabObligationsHtml(detail);
  else tabBody = renderTabTimelineHtml(detail);

  return `
    <div class="mc-detail-card">
      <div class="mc-detail-head">
        <div class="mc-detail-title-wrap">
          <div class="mc-detail-title-row">
            <h3>${esc(m.title)}</h3>
            ${pill(st.label, st.color)}
            ${!m.clean_room_verified ? pill('⛔ Clean-Room Violation', 'var(--red)') : ''}
          </div>
          <div class="mc-detail-meta mono">
            <span>${esc(m.resolved_url || m.target_url)}</span>
            <span>· ${esc(m.project_slug)}</span>
            ${m.config?.preview_subdomain && !m.summary?.deployment?.url ? `<span>· Preview: ${esc(m.config.preview_subdomain)}.mexxai.com (chưa publish)</span>` : ''}
            ${(() => {
              const bb = m.summary?.blackbox_auth || m.preflight?.blackbox_login || null;
              if (m.preflight?.blackbox_login_queued && m.status === 'preflight') {
                return '<span>· Auth: Đang đăng nhập...</span>';
              }
              if (bb?.ok) {
                const lbl = bb.authenticated ? `${bb.auth_method || 'auth'}${bb.account_email ? ' (' + bb.account_email + ')' : ''}` : 'Public';
                return `<span>· Auth: ${esc(lbl)}</span>`;
              }
              if (bb && !bb.ok) {
                return `<span style="color:var(--yellow)">· Auth: ${esc(bb.verdict || 'BLOCKED')}</span>`;
              }
              return '';
            })()}
            <span>· ${Number(m.total_tokens || 0).toLocaleString()} tok</span>
          </div>
        </div>
        <div class="mc-detail-actions">
          ${!isTerminal && !isPaused && !isAwaiting ? `<button type="button" class="btn btn-xs btn-primary" id="mc-act-step" ${m.worker_active ? 'disabled' : ''}>Chạy 1 vòng</button>` : ''}
          ${showHeaderAuthBtn ? `<button type="button" class="btn btn-xs" id="mc-act-blackbox-login" ${m.worker_active ? 'disabled' : ''}>Blackbox Login</button>` : ''}
          ${canEnableAI ? `<label class="mc-opt-group">
            <input id="mc-enable-project-ai" type="checkbox" autocomplete="off" />
            <span>${m.config?.project_ai ? 'Tăng hạn mức AI' : 'Bật AI khi chạy lại'} · 6 lượt mỗi vòng, có thể tính phí</span>
          </label>` : ''}
          ${showHeaderReauditBtn ? `<button type="button" class="btn btn-xs btn-primary" id="mc-act-reaudit-rerun">Kiểm toán &amp; Chạy lại</button>` : ''}
          ${isPaused ? `<button type="button" class="btn btn-xs btn-primary" id="mc-act-resume">${extendOnResume ? '▶ Tiếp tục (+100 vòng)' : '▶ Tiếp tục'}</button>` : ''}
          ${!isTerminal && !isPaused ? `<button type="button" class="btn btn-xs" id="mc-act-pause">Tạm dừng</button>` : ''}
          ${!isTerminal && !isPaused ? `<button type="button" class="btn btn-xs" id="mc-act-preflight" ${m.worker_active ? 'disabled' : ''}>Preflight</button>` : ''}
          ${!isTerminal ? `<button type="button" class="btn btn-xs" style="color:var(--red);border-color:rgba(241,91,88,.4)" id="mc-act-cancel">Hủy</button>` : ''}
        </div>
      </div>

      ${renderPreflightBannerHtml(detail)}
      ${renderPhaseStepperHtml(detail)}

      <div class="mc-tabs" role="tablist">
        <button type="button" role="tab" aria-selected="${state.activeTab === 'overview' ? 'true' : 'false'}" class="mc-tab ${state.activeTab === 'overview' ? 'active' : ''}" data-mc-tab="overview">Tổng quan</button>
        <button type="button" role="tab" aria-selected="${state.activeTab === 'org' ? 'true' : 'false'}" class="mc-tab ${state.activeTab === 'org' ? 'active' : ''}" data-mc-tab="org">Tổ chức AI <span class="kz-tab-count mono">${(detail.agents || []).length}</span></button>
        <button type="button" role="tab" aria-selected="${state.activeTab === 'consensus' ? 'true' : 'false'}" class="mc-tab ${state.activeTab === 'consensus' ? 'active' : ''}" data-mc-tab="consensus">Đồng thuận <span class="kz-tab-count mono">${(detail.consensus_votes || []).length}</span></button>
        <button type="button" role="tab" aria-selected="${state.activeTab === 'obligations' ? 'true' : 'false'}" class="mc-tab ${state.activeTab === 'obligations' ? 'active' : ''}" data-mc-tab="obligations">Obligations <span class="kz-tab-count mono">${(detail.obligations || []).length}</span></button>
        <button type="button" role="tab" aria-selected="${state.activeTab === 'timeline' ? 'true' : 'false'}" class="mc-tab ${state.activeTab === 'timeline' ? 'active' : ''}" data-mc-tab="timeline">Nhật ký <span class="kz-tab-count mono">${(detail.iterations || []).length}</span></button>
      </div>

      <div>${tabBody}</div>
    </div>
  `;
}

function render() {
  if (!state.rootEl) return;
  state.rootEl.innerHTML = `
    <div class="mc-shell">
      ${renderLauncherHtml()}
      ${renderMissionStripHtml()}
      ${renderSelectedMissionHtml()}
    </div>
  `;
  bindEvents();
}

function bindEvents() {
  const root = state.rootEl;
  if (!root) return;

  root.querySelector('#mc-toggle-launcher')?.addEventListener('click', () => {
    const currentlyCollapsed = state.launcherCollapsed === null
      ? state.missions.length > 0
      : Boolean(state.launcherCollapsed && state.missions.length > 0);
    state.launcherCollapsed = !currentlyCollapsed;
    render();
  });

  root.querySelector('#mc-adv-opts')?.addEventListener('toggle', (ev) => {
    state.advancedOpen = Boolean(ev.currentTarget.open);
  });

  root.querySelector('#mc-arch-fold')?.addEventListener('toggle', (ev) => {
    state.archOpen = Boolean(ev.currentTarget.open);
  });

  root.querySelector('#mc-create-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const btn = root.querySelector('#mc-launch-submit');
    const target_url = root.querySelector('#mc-target-url')?.value.trim() || '';
    const title = root.querySelector('#mc-title')?.value.trim() || '';
    const preview_subdomain = root.querySelector('#mc-preview-subdomain')?.value.trim() || '';
    const authMode = root.querySelector('#mc-auth-mode')?.value || 'auto';
    const gmailAccount = root.querySelector('#mc-gmail-account')?.value.trim() || '';
    const horizon_hours = Number(root.querySelector('#mc-horizon')?.value || 168);
    const chrome_profile = root.querySelector('#mc-chrome-profile')?.value || 'auto';
    const target_parity_pct = Number(root.querySelector('#mc-target-parity')?.value || 99);
    const consensus_threshold_pct = Number(root.querySelector('#mc-consensus')?.value || 80);
    if (!target_url) return;
    if (btn) {
      btn.disabled = true;
      btn.textContent = 'Đang quét...';
    }
    const authConfig = {
      project_ai_calls: 6,
      project_ai: root.querySelector('#mc-project-ai')?.checked === true,
      repository_discovery: {
        docker_trials: root.querySelector('#mc-docker-trials')?.checked ?? true,
        evaluate_updates: root.querySelector('#mc-evaluate-updates')?.checked ?? false,
      },
      backend_strategy: root.querySelector('#mc-backend-strategy')?.value || 'auto',
      auto_blackbox_login: authMode !== 'manual',
      blackbox_auth_provider: authMode === 'manual' ? 'auto' : authMode,
      ...(gmailAccount ? { blackbox_gmail_account: gmailAccount } : {}),
    };
    try {
      const { data } = await mcApi('/api/missions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          playbook_key: 'website-reverse-engineer',
          target_url,
          title,
          ...(preview_subdomain ? { preview_subdomain } : {}),
          horizon_hours,
          chrome_profile,
          target_parity_pct,
          consensus_threshold_pct,
          auto_start: true,
          config: authConfig,
        }),
      });
      if (data?.ok) {
        state.selectedMissionId = data.mission.id;
        state.selectedDetail = data;
        state.launcherCollapsed = true;
        state.activeTab = 'overview';
        const reservedUrl = data.mission.config?.preview_url || '';
        window.toast?.(
          `🚀 Đã khởi tạo Mission: ${data.mission.title}${reservedUrl ? ` · đặt chỗ ${reservedUrl} (chưa publish)` : ''}`,
          'var(--green)',
        );
        await refreshMissionData();
        state.onMutated?.();
      } else {
        window.toast?.(`❌ ${data?.error || 'Tạo mission thất bại'}`, 'var(--red)');
      }
    } finally {
      if (btn && btn.isConnected) {
        btn.disabled = false;
        btn.textContent = 'Quét & Chạy';
      }
    }
  });

  root.querySelectorAll('[data-mc-select]').forEach((el) => {
    el.addEventListener('click', async () => {
      state.selectedMissionId = el.dataset.mcSelect;
      await refreshMissionData();
    });
  });

  root.querySelectorAll('[data-mc-tab]').forEach((b) => {
    b.addEventListener('click', () => {
      state.activeTab = b.dataset.mcTab || 'overview';
      render();
    });
  });

  root.querySelectorAll('[data-mc-ob-filter]').forEach((b) => {
    b.addEventListener('click', () => {
      state.obligationFilter = b.dataset.mcObFilter || 'all';
      render();
    });
  });

  const mid = state.selectedDetail?.mission?.id;
  if (!mid) return;

  const runBlackboxLoginTrigger = async (btnEl, profileOverride = '') => {
    if (btnEl) btnEl.disabled = true;
    const { data } = await mcApi(`/api/missions/${encodeURIComponent(mid)}/blackbox-login`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        ...(profileOverride ? { chrome_profile: profileOverride } : {}),
        keep_open: true,
        auto_resume: true,
        sync: false,
      }),
    });
    window.toast?.(
      data?.ok
        ? '🤖 Đã kích hoạt Blackbox Auto-Login trên Chrome (xem trực tiếp ở mục Tiến trình khác bên dưới)'
        : `❌ ${data?.error || 'Không chạy được Blackbox Login'}`,
      data?.ok ? 'var(--green)' : 'var(--red)'
    );
    await refreshMissionData();
    state.onMutated?.();
  };

  root.querySelectorAll('[data-mc-blackbox-login]').forEach((b) => {
    b.addEventListener('click', () => runBlackboxLoginTrigger(b, b.dataset.mcBlackboxLogin || ''));
  });
  root.querySelector('#mc-act-blackbox-login')?.addEventListener('click', (e) => {
    runBlackboxLoginTrigger(e.currentTarget, '');
  });

  root.querySelectorAll('[data-mc-open-chrome]').forEach((b) => {
    b.addEventListener('click', async () => {
      const profile = b.dataset.mcOpenChrome;
      const url = (b.dataset.mcChromeUrl || '').trim();
      b.disabled = true;
      const { data } = await mcApi('/api/chrome-profiles/open', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ profile, ...(url ? { url } : {}), new_window: 'if_busy', wait_ready: true }),
      });
      b.disabled = false;
      const openedWin = Boolean(data?.result?.already_running && data?.result?.opened_new_window);
      window.toast?.(
        data?.ok
          ? (openedWin
              ? `🪟 Đã tách window mới trong Chrome '${profile}' — hãy đăng nhập trang đích rồi bấm Đã sẵn sàng`
              : `🌐 Đã mở Chrome Profile '${profile}' — hãy đăng nhập trang đích rồi bấm Đã sẵn sàng`)
          : `❌ ${data?.error || 'Không mở được Chrome'}`,
        data?.ok ? 'var(--green)' : 'var(--red)'
      );
    });
  });

  root.querySelectorAll('[data-mc-fulfill], [data-mc-dismiss]').forEach((b) => {
    b.addEventListener('click', async () => {
      const isDismiss = Boolean(b.dataset.mcDismiss);
      const reqId = b.dataset.mcFulfill || b.dataset.mcDismiss;
      b.disabled = true;
      const { data } = await mcApi(`/api/missions/${encodeURIComponent(mid)}/resources/${encodeURIComponent(reqId)}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: isDismiss ? 'dismissed' : 'fulfilled', auto_resume: true }),
      });
      window.toast?.(
        data?.ok ? '✅ Đã xác nhận tài nguyên — Mission tự động tiếp tục!' : `❌ ${data?.error}`,
        data?.ok ? 'var(--green)' : 'var(--red)'
      );
      await refreshMissionData();
      state.onMutated?.();
    });
  });

  root.querySelector('#mc-act-step')?.addEventListener('click', async (e) => {
    e.currentTarget.disabled = true;
    const { data } = await mcApi(`/api/missions/${encodeURIComponent(mid)}/step`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ sync: false }),
    });
    if (!data?.ok) window.toast?.(`❌ ${data?.error || 'Không thể chạy mission'}`);
    else if (data.dispatched) window.toast?.('⚡ Đã gửi yêu cầu chạy một vòng');
    else window.toast?.('Chưa thể chạy thêm vòng mới. Kiểm tra trạng thái mission và lịch triển khai.');
    await refreshMissionData();
    state.onMutated?.();
  });

  root.querySelector('#mc-act-pause')?.addEventListener('click', async () => {
    const { data } = await mcApi(`/api/missions/${encodeURIComponent(mid)}/pause`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reason: 'Paused by operator' }),
    });
    window.toast?.(data?.ok ? '⏸ Đã tạm dừng Mission' : `❌ ${data?.error}`);
    await refreshMissionData();
    state.onMutated?.();
  });

  root.querySelector('#mc-act-resume')?.addEventListener('click', async () => {
    const prevMax = Number(state.selectedDetail?.mission?.max_iterations || 0);
    const { data } = await mcApi(`/api/missions/${encodeURIComponent(mid)}/resume`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ auto_step: true, enable_project_ai: root.querySelector('#mc-enable-project-ai')?.checked === true }),
    });
    const nextMax = Number(data?.mission?.max_iterations || 0);
    const extNote = nextMax > prevMax ? ` (đã nới trần lên ${nextMax} vòng)` : '';
    window.toast?.(data?.ok ? `▶ Đã tiếp tục Mission tự chạy${extNote}` : `❌ ${data?.error}`, data?.ok ? 'var(--green)' : 'var(--red)');
    await refreshMissionData();
    state.onMutated?.();
  });

  root.querySelector('#mc-act-preflight')?.addEventListener('click', async () => {
    const { data } = await mcApi(`/api/missions/${encodeURIComponent(mid)}/preflight`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    });
    window.toast?.(data?.ok ? '🔍 Đã quét lại Preflight' : `❌ ${data?.error}`);
    await refreshMissionData();
  });

  root.querySelector('#mc-act-cancel')?.addEventListener('click', async () => {
    if (!window.confirm('Xác nhận hủy mission dài hạn này?')) return;
    const { data } = await mcApi(`/api/missions/${encodeURIComponent(mid)}/cancel`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    });
    window.toast?.(data?.ok ? '⏹ Đã hủy Mission' : `❌ ${data?.error}`);
    await refreshMissionData();
    state.onMutated?.();
  });

  root.querySelector('#mc-directive-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const inp = root.querySelector('#mc-directive-input');
    const directive = inp?.value.trim() || '';
    if (!directive) return;
    const { data } = await mcApi(`/api/missions/${encodeURIComponent(mid)}/directive`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ directive }),
    });
    if (data?.ok) {
      if (inp) inp.value = '';
      window.toast?.('🧠 Đã gửi chỉ thị bổ sung cho CEO', 'var(--green)');
      await refreshMissionData();
    } else {
      window.toast?.(`❌ ${data?.error}`, 'var(--red)');
    }
  });

  const handleQuickReauditRerun = async (btnEl) => {
    if (btnEl) {
      btnEl.disabled = true;
      btnEl.textContent = 'Đang kiểm toán...';
    }
    try {
      const { data } = await mcApi(`/api/missions/${encodeURIComponent(mid)}/reopen`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ feedback: '', auto_step: true, enable_project_ai: root.querySelector('#mc-enable-project-ai')?.checked === true }),
      });
      window.toast?.(
        data?.ok
          ? '🔄 Đã kích hoạt vòng kiểm toán & nâng cấp thật (tự động build & cập nhật live khi xong)!'
          : `❌ ${data?.error || 'Không mở lại được Mission'}`,
        data?.ok ? 'var(--green)' : 'var(--red)'
      );
      await refreshMissionData();
      state.onMutated?.();
    } finally {
      if (btnEl && btnEl.isConnected) {
        btnEl.disabled = false;
        btnEl.textContent = 'Kiểm toán & Chạy lại';
      }
    }
  };
  root.querySelector('#mc-act-reaudit-rerun')?.addEventListener('click', (e) => handleQuickReauditRerun(e.currentTarget));
  root.querySelector('#mc-banner-reaudit-rerun')?.addEventListener('click', (e) => handleQuickReauditRerun(e.currentTarget));

  root.querySelector('#mc-reopen-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const inp = root.querySelector('#mc-reopen-input');
    const btn = root.querySelector('#mc-reopen-btn');
    const feedback = inp?.value.trim() || '';
    if (!feedback) return;
    if (btn) {
      btn.disabled = true;
      btn.textContent = 'Đang mở lại...';
    }
    try {
      const { data } = await mcApi(`/api/missions/${encodeURIComponent(mid)}/reopen`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ feedback, auto_step: true, enable_project_ai: root.querySelector('#mc-enable-project-ai')?.checked === true }),
      });
      if (data?.ok) {
        if (inp) inp.value = '';
        window.toast?.('🔁 Đã mở lại Mission và kích hoạt vòng vá theo góp ý!', 'var(--green)');
        await refreshMissionData();
        state.onMutated?.();
      } else {
        window.toast?.(`❌ ${data?.error || 'Không mở lại được Mission'}`, 'var(--red)');
      }
    } finally {
      if (btn && btn.isConnected) {
        btn.disabled = false;
        btn.textContent = 'Mở lại & Vá';
      }
    }
  });

  root.querySelector('#mc-deploy-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const subInp = root.querySelector('#mc-deploy-subdomain');
    const btn = root.querySelector('#mc-deploy-btn');
    const subdomain = subInp?.value.trim() || '';
    if (btn) {
      btn.disabled = true;
      btn.textContent = 'Đang deploy...';
    }
    try {
      const { data } = await mcApi(`/api/missions/${encodeURIComponent(mid)}/deploy`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ subdomain, attach_mexxai_tunnel: Boolean(subdomain) }),
      });
      if (data?.ok) {
        const liveUrl = data.deployment?.url || '';
        if (data.deployment?.healthy) {
          window.toast?.(`🚀 Đã khởi chạy live: ${liveUrl}`, 'var(--green)');
        } else {
          window.toast?.(`⚠️ Đã build ${liveUrl} nhưng cần kiểm tra: ${data.deployment?.health_error || 'Check logs'}`, 'var(--yellow,#d29922)');
        }
        await refreshMissionData();
        state.onMutated?.();
      } else {
        window.toast?.(`❌ ${data?.error || 'Deploy thất bại'}`, 'var(--red)');
      }
    } finally {
      if (btn && btn.isConnected) {
        btn.disabled = false;
        btn.textContent = 'Rebuild & Deploy';
      }
    }
  });

  root.querySelector('#mc-spawn-agent-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const payload = {
      role_key: root.querySelector('#mc-ag-role')?.value.trim() || '',
      display_name: root.querySelector('#mc-ag-name')?.value.trim() || '',
      department: root.querySelector('#mc-ag-dept')?.value || 'engineering',
      model_gateway: root.querySelector('#mc-ag-gw')?.value || '',
      system_charter: root.querySelector('#mc-ag-charter')?.value.trim() || '',
    };
    const { data } = await mcApi(`/api/missions/${encodeURIComponent(mid)}/agents`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    window.toast?.(data?.ok ? `🏢 Đã tuyển vai trò ${payload.role_key}` : `❌ ${data?.error}`, data?.ok ? 'var(--green)' : 'var(--red)');
    await refreshMissionData();
  });
}

export async function mountMissionControl(rootEl, { onMutated = null } = {}) {
  stopMissionControlPolling();
  state.rootEl = rootEl;
  state.onMutated = onMutated;
  await refreshMissionData();
  scheduleMissionPoll();
}
