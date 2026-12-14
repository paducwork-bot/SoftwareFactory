// Phase 8: Long-Horizon Autonomous Mission Control UI (ES Module, Zero-Build)
// Renders Playbook Launcher, Active Missions Switcher, Preflight Resource Cards,
// 8-Phase Pipeline, 99% Parity Scorecard, Self-Generated AI Org Chart, >80% Consensus Council,
// REA Obligation Ledger, and Loop Timeline.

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
  return `<span class="mono" style="display:inline-flex;align-items:center;padding:2px 8px;border-radius:10px;font-size:10.5px;line-height:1.35;white-space:nowrap;border:1px solid ${colorVar};color:${colorVar}">${esc(label)}</span>`;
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
      return { label: '● Đang tự chạy', color: 'var(--accent)' };
    case 'org_provisioning':
      return { label: '🏢 Đang lập Org AI', color: 'var(--cyan)' };
    case 'consensus_review':
      return { label: '🗳️ Đang biểu quyết >80%', color: 'var(--cyan)' };
    case 'preflight':
      return { label: '🔍 Đang quét Preflight', color: 'var(--accent)' };
    case 'awaiting_resources':
      return { label: '⏳ Chờ tài nguyên Preflight', color: 'var(--yellow)' };
    case 'paused':
      return { label: '⏸ Tạm dừng', color: 'var(--muted)' };
    case 'completed':
      return { label: '✓ Hoàn thành 99%', color: 'var(--green)' };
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
  launcherCollapsed: false,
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
    // Avoid clobbering focused inputs while user is typing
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

function renderToolchainBadges(tc, gateways) {
  const tools = tc?.tools || {};
  const bb = tools.blackbox_login || tc?.blackbox_login || {};
  const pillTool = (label, info) => {
    const ok = Boolean(info?.installed);
    const ver = info?.version ? ` ${info.version}` : '';
    return `<span class="mc-tool-pill ${ok ? 'is-ok' : 'is-warn'}" title="${esc(info?.path || '')}">${ok ? '✓' : '!'} ${esc(label)}${esc(ver)}</span>`;
  };
  const bbTitle = bb?.installed
    ? `Blackbox Login (${bb.default_profile || tc?.default_chrome_profile || 'shared'}${bb.default_email_base ? ' · ' + bb.default_email_base : ''}${bb.mail_ready ? ' · Gmail OTP/OAuth sẵn sàng' : ''})`
    : 'Blackbox Login chưa sẵn sàng';
  const gwCount = (gateways || []).length;
  return `
    <div class="mc-tool-pills">
      <span class="mc-tool-pill ${bb?.installed ? 'is-ok' : 'is-warn'}" title="${esc(bbTitle)}">${bb?.installed ? '✓' : '!'} Blackbox Login</span>
      ${pillTool('REA', tools.rea)}
      ${pillTool('Perfectclone', tools.perfectclone)}
      ${pillTool('Dittu', tools.dittu)}
      <span class="mc-tool-pill ${gwCount > 0 ? 'is-ok' : 'is-warn'}">⚡ ${gwCount} Model Gateway${gwCount === 1 ? '' : 's'}</span>
    </div>
  `;
}

function renderLauncherHtml() {
  const profiles = state.toolchain?.chrome_profiles || [];
  const bbInfo = state.toolchain?.blackbox_login || state.toolchain?.tools?.blackbox_login || {};
  const defaultGmailPlaceholder = bbInfo.default_email_base || 'Tự dò Gmail (OAuth/OTP)';
  const defaultProfileLabel = state.toolchain?.default_chrome_profile || bbInfo.default_profile || 'shared';
  const profileOpts = [
    `<option value="auto">Chrome Profile: Mặc định dùng chung (${esc(defaultProfileLabel)})</option>`,
    ...profiles.map((p) => `<option value="${esc(p.name)}">${esc(p.name)} (CDP :${esc(p.debug_port || 9222)})</option>`),
  ].join('');
  const collapsed = state.launcherCollapsed && state.missions.length > 0;

  return `
    <div class="mc-launcher">
      <div class="mc-launcher-head">
        <div class="mc-launcher-title">
          <h3>🚀 Giao nhiệm vụ Vòng lặp Dài hạn (Long-Horizon Mission Control)</h3>
          <div class="mc-launcher-sub">
            Thả link website → <strong>Blackbox Auto-Login</strong> tự đăng nhập 100% (tái sử dụng phiên Chrome, tự đăng ký + lấy OTP/link Gmail, hoặc Google OAuth) → tự sinh tổ chức AI (CEO, Team Lead, REA, Builders, QA, UX Critic), đồng thuận <strong>&gt;80%</strong> tự duyệt, xây app <strong>multi-user thương mại hóa (0 gọi API gốc)</strong> hướng tới <strong>99% parity</strong>.
          </div>
        </div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          ${renderToolchainBadges(state.toolchain, state.verifiedGateways)}
          ${state.missions.length ? `<button type="button" class="btn btn-xs" id="mc-toggle-launcher">${collapsed ? '+ Giao Mission mới' : 'Thu gọn form'}</button>` : ''}
        </div>
      </div>

      ${collapsed ? '' : `
        <div class="mc-playbook-strip">
          ${(state.playbooks || []).map((pb) => {
            const active = pb.status === 'active';
            return `
              <div class="mc-playbook-card ${active ? 'is-selected' : 'is-planned'}" data-playbook="${esc(pb.key)}">
                <div class="mc-playbook-top">
                  <span class="mc-playbook-name">${esc(pb.name)}</span>
                  ${pill(pb.badge || pb.status, active ? 'var(--accent)' : 'var(--muted)')}
                </div>
                <div class="mc-playbook-desc">${esc(pb.description)}</div>
              </div>
            `;
          }).join('')}
        </div>

        <form id="mc-create-form">
          <div class="mc-launch-form">
            <input id="mc-target-url" type="url" class="input-dark" required placeholder="https://www.tiktok.com hoặc https://ieltsleague.app ..." autocomplete="off" />
            <input id="mc-title" type="text" class="input-dark" placeholder="Tên mission (tùy chọn)" autocomplete="off" />
            <button type="submit" class="btn btn-primary mc-launch-btn" id="mc-launch-submit">🚀 Quét Preflight &amp; Chạy</button>
          </div>
          <div class="mc-launch-opts">
            <label class="mc-opt-group">
              <span>Blackbox Login:</span>
              <select id="mc-auth-mode" class="input-dark">
                <option value="auto" selected>🤖 Tự động 100% (Session → Auto-Signup/OTP → Google)</option>
                <option value="google">🔐 Google / Gmail OAuth</option>
                <option value="email">📧 Email / Tự đăng ký + Gmail OTP</option>
                <option value="manual">🖐 Thủ công (Chờ tôi đăng nhập)</option>
              </select>
            </label>
            <label class="mc-opt-group">
              <span>Gmail OAuth/OTP:</span>
              <input id="mc-gmail-account" type="email" class="input-dark" placeholder="${esc(defaultGmailPlaceholder)}" style="width:175px" autocomplete="off" />
            </label>
            <label class="mc-opt-group">
              <span>Thời hạn vòng lặp:</span>
              <select id="mc-horizon" class="input-dark">
                <option value="168" selected>7 ngày (168h · full-time)</option>
                <option value="72">3 ngày (72h)</option>
                <option value="24">24 giờ</option>
                <option value="336">14 ngày (336h)</option>
              </select>
            </label>
            <label class="mc-opt-group">
              <span>Chrome Profile:</span>
              <select id="mc-chrome-profile" class="input-dark">${profileOpts}</select>
            </label>
            <label class="mc-opt-group">
              <span>Mục tiêu Parity:</span>
              <input id="mc-target-parity" type="number" class="input-dark" min="80" max="100" step="0.5" value="99" style="width:62px" />%
            </label>
            <label class="mc-opt-group">
              <span>Ngưỡng Đồng thuận:</span>
              <input id="mc-consensus" type="number" class="input-dark" min="51" max="99" step="1" value="80" style="width:58px" />%
            </label>
          </div>
        </form>
      `}
    </div>
  `;
}

function renderMissionStripHtml() {
  if (!state.missions.length) {
    return `
      <div class="card" style="text-align:center;padding:22px;color:var(--muted);font-size:12.5px">
        Chưa có nhiệm vụ dài hạn nào. Hãy dán URL website ở trên (ví dụ <code>https://www.tiktok.com</code> hoặc <code>https://upstart-astro.pages.dev</code>) để chạy <strong>Preflight Recon</strong> và tự sinh tổ chức AI.
      </div>
    `;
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
              <span>${m.clean_room_verified ? '🛡️ Clean' : '⚠️ Origin!'} · 🏢 ${m.agent_count || 0}</span>
            </div>
          </div>
        `;
      }).join('')}
    </div>
  `;
}

function renderPreflightBannerHtml(detail) {
  const m = detail.mission || {};
  const pf = m.preflight || {};
  const bbAuth = m.summary?.blackbox_auth || pf.blackbox_login || null;
  const bbQueued = Boolean(pf.blackbox_login_queued && m.status === 'preflight');
  const reqs = detail.resource_requests || [];
  if (!reqs.length && !bbQueued && !bbAuth) return '';
  const pendingBlocking = reqs.filter((r) => r.severity === 'blocking' && r.status === 'pending');
  const pendingOpt = reqs.filter((r) => r.severity !== 'blocking' && r.status === 'pending');
  const autoSat = reqs.filter((r) => r.status === 'auto_satisfied' || r.status === 'fulfilled');

  if (!pendingBlocking.length && !pendingOpt.length && !autoSat.length && !bbQueued) return '';

  const headline = bbQueued
    ? `🤖 Đang chạy Blackbox Auto-Login trên Chrome \`${esc(m.chrome_profile || 'web-qa')}\` (tự động kiểm tra phiên → tự đăng ký + Gmail OTP → Google OAuth)...`
    : pendingBlocking.length
      ? `⚠️ Preflight cần hỗ trợ ${pendingBlocking.length} tài nguyên tối thiểu (hoặc bấm Tự đăng nhập Blackbox để thử lại)`
      : '✅ Preflight & Blackbox Auth đã sẵn sàng 100% tự động (WD_BLACK + Chrome CDP)';

  return `
    <div class="mc-preflight-box ${pendingBlocking.length && !bbQueued ? '' : 'is-clear'}">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <strong style="font-size:12.5px">${headline}</strong>
        <span class="mono" style="font-size:11px;color:var(--muted)">
          Tự đáp ứng: ${autoSat.length} · Chờ xác nhận: ${pendingBlocking.length + pendingOpt.length}
        </span>
      </div>

      ${!bbQueued ? [...pendingBlocking, ...pendingOpt].map((r) => {
        const isAuthReq = r.kind === 'chrome_login' || r.kind === 'captcha_handoff';
        return `
        <div class="mc-req-row">
          <div class="mc-req-main">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              ${pill(r.severity === 'blocking' ? 'BẮT BUỘC' : 'TÙY CHỌN', r.severity === 'blocking' ? 'var(--yellow)' : 'var(--muted)')}
              <strong style="font-size:12.5px">${esc(r.title)}</strong>
            </div>
            <div style="font-size:11.5px;color:var(--muted)">${esc(r.description)}</div>
            ${r.instructions ? `<div class="mc-req-instructions">${esc(r.instructions)}</div>` : ''}
          </div>
          <div class="mc-req-actions">
            ${isAuthReq ? `<button type="button" class="btn btn-xs btn-primary" data-mc-blackbox-login="${esc(r.chrome_profile || m.chrome_profile || '')}" ${m.worker_active ? 'disabled' : ''}>🤖 Tự đăng nhập Blackbox</button>` : ''}
            ${r.chrome_profile ? `<button type="button" class="btn btn-xs" data-mc-open-chrome="${esc(r.chrome_profile)}" data-mc-chrome-url="${esc(r.target_url || '')}">🌐 Mở Chrome (${esc(r.chrome_profile)})</button>` : ''}
            <button type="button" class="btn btn-xs ${isAuthReq ? '' : 'btn-primary'}" data-mc-fulfill="${esc(r.id)}">✅ Đã sẵn sàng — Chạy tự động</button>
            ${r.severity !== 'blocking' ? `<button type="button" class="btn btn-xs" data-mc-dismiss="${esc(r.id)}">Bỏ qua</button>` : ''}
          </div>
        </div>
      `;
      }).join('') : ''}

      ${autoSat.length ? `
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          ${autoSat.map((r) => `
            <span class="mc-tool-pill is-ok" title="${esc(r.auto_satisfied_from || r.description)}">
              ✓ ${esc(r.title)}${r.auto_satisfied_from ? ' · ' + esc(r.auto_satisfied_from) : ''}
            </span>
          `).join('')}
        </div>
      ` : ''}
    </div>
  `;
}

function renderPhaseStepperHtml(detail) {
  const phases = detail.playbook?.phases || [
    { key: 'preflight', label: 'Preflight' },
    { key: 'discovery_rea', label: 'REA + Capture' },
    { key: 'org_bootstrap', label: 'Tổ chức AI' },
    { key: 'architecture_spec', label: 'Spec Clean-Room' },
    { key: 'build_loop', label: 'Vòng lặp Xây' },
    { key: 'verify_compare', label: 'Đối chiếu 99%' },
    { key: 'consensus_gate', label: 'Đồng thuận >80%' },
    { key: 'release_ready', label: 'Thương mại' },
  ];
  const cur = detail.mission.current_phase;
  const curIdx = Math.max(0, phases.findIndex((p) => p.key === cur));
  const isDoneAll = detail.mission.status === 'completed';

  return `
    <div class="mc-stepper">
      ${phases.map((p, idx) => {
        const cls = isDoneAll || idx < curIdx ? 'is-done' : (idx === curIdx ? 'is-active' : '');
        const icon = isDoneAll || idx < curIdx ? '✓' : (idx === curIdx ? '●' : String(idx + 1));
        return `
          <div class="mc-step ${cls}">
            <span class="mc-step-idx mono">${icon} · P${idx + 1}</span>
            <span>${esc(p.label)}</span>
          </div>
        `;
      }).join('')}
    </div>
  `;
}

function renderDeploymentBarHtml(detail) {
  const m = detail.mission;
  const dep = (m.summary && m.summary.deployment) || null;
  const defaultSub = (dep && dep.subdomain)
    || String(m.project_slug || 'preview').replace(/-clone$/i, '').replace(/[^a-z0-9-]+/gi, '-').toLowerCase().slice(0, 24)
    || 'preview';
  const showBar = m.status === 'completed' || Number(m.iteration_count || 0) >= 1 || Boolean(dep);
  if (!showBar) return '';

  return `
    <div class="card" style="background:var(--bg);margin:0 0 12px;border-color:${dep?.url ? 'rgba(63,185,80,.45)' : 'var(--border)'}">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap">
        <div>
          <strong style="font-size:12.5px">
            ${dep?.url
              ? `🚀 Live Preview đang hoạt động · <a href="${esc(dep.url)}" target="_blank" rel="noopener noreferrer" style="color:var(--green);text-decoration:underline">${esc(dep.url)}</a>`
              : '🚀 Khởi chạy Live Preview &amp; Gắn tên miền phụ *.mexxai.com'}
          </strong>
          <div class="mono" style="font-size:11px;color:var(--muted);margin-top:2px">
            ${dep?.url
              ? `Local: ${esc(dep.local_url || '')} · Port ${esc(dep.port || '')} · Service: ${esc(dep.service_label || '')} · ${dep.healthy ? '✓ Healthy' : '⚠️ Check logs'}`
              : 'Build production trực tiếp trên WD_BLACK, tạo LaunchAgent tự chạy nền và gắn Cloudflare Tunnel *.mexxai.com trong 1 bấm.'}
          </div>
        </div>
        <form id="mc-deploy-form" style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
          <div style="display:flex;align-items:center;gap:3px">
            <input id="mc-deploy-subdomain" type="text" class="input-dark mono" value="${esc(defaultSub)}" placeholder="vd: trade" style="width:120px;font-size:11.5px;padding:4px 7px" />
            <span class="mono" style="font-size:11px;color:var(--muted)">.mexxai.com</span>
          </div>
          <button type="submit" class="btn btn-xs btn-primary" id="mc-deploy-btn">
            ${dep?.url ? '🔄 Rebuild &amp; Deploy lại' : '🚀 Build &amp; Gắn mexxai.com'}
          </button>
          ${dep?.url ? `<a href="${esc(dep.url)}" target="_blank" rel="noopener noreferrer" class="btn btn-xs" style="border-color:rgba(63,185,80,.5);color:var(--green)">🌐 Mở Web</a>` : ''}
        </form>
      </div>
    </div>
  `;
}

function renderTabOverviewHtml(detail) {
  const m = detail.mission;
  const sum = m.summary || {};
  const pf = m.preflight || {};
  const target = Number(m.target_parity_pct || 99);
  const overall = Number(m.current_overall_parity || 0);
  const funcPct = Number(m.current_functional_parity || 0);
  const uxPct = Number(m.current_ux_parity || 0);
  const reaCov = Number(m.rea_coverage_pct || 0);
  const topGaps = Array.isArray(sum.top_gaps) ? sum.top_gaps : (detail.iterations?.[0]?.gaps) || [];
  const residualNotes = Array.isArray(sum.residual_notes) ? sum.residual_notes : [];

  const ra = sum.reality_audit || null;
  const raBanner = ra && !ra.passed
    ? `<div class="mc-preflight-box" style="margin-bottom:12px">
         <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
           <strong style="font-size:12.5px">🔬 Anti-Stub Reality Audit: Phát hiện ${(ra.missing_capabilities || []).length} tính năng thật chưa hoàn thiện (Trần điểm bị khóa ≤ ${Number(ra.score_cap_pct || 90).toFixed(1)}%)</strong>
           <button type="button" class="btn btn-xs btn-primary" id="mc-banner-reaudit-rerun">🔄 Chạy lại nâng cấp lên 99% thật</button>
         </div>
         <div style="display:flex;gap:6px;flex-wrap:wrap">
           ${(ra.missing_capabilities || []).map((c) => `<span class="mc-tool-pill is-warn" title="${esc(c.hint || c.title)}">⚠️ ${esc(c.key)}</span>`).join('')}
         </div>
       </div>`
    : '';

  return `
    ${renderDeploymentBarHtml(detail)}
    ${raBanner}
    <div class="mc-parity-grid">
      <div class="mc-parity-tile">
        <div class="mc-parity-label">Độ giống Tổng thể / ${target}%</div>
        <div class="mc-parity-val" style="color:${overall >= target ? 'var(--green)' : 'var(--accent)'}">${overall.toFixed(1)}%</div>
        <div class="mc-progress-track">
          <div class="mc-progress-fill" style="width:${Math.min(100, overall)}%"></div>
          <div class="mc-progress-marker" style="left:${Math.min(99, target)}%"></div>
        </div>
        <div style="font-size:11px;color:var(--muted)">Vòng #${m.iteration_count}/${m.max_iterations} · Hạn ${m.horizon_hours}h</div>
      </div>
      <div class="mc-parity-tile">
        <div class="mc-parity-label">Chức năng &amp; Multi-User</div>
        <div class="mc-parity-val">${funcPct.toFixed(1)}%</div>
        <div class="mc-progress-track"><div class="mc-progress-fill" style="width:${Math.min(100, funcPct)}%"></div></div>
        <div style="font-size:11px;color:var(--muted)">Obligations: ${m.obligations_verified || 0}/${m.obligations_total || 0} verified</div>
      </div>
      <div class="mc-parity-tile">
        <div class="mc-parity-label">Trải nghiệm UX &amp; Pixel</div>
        <div class="mc-parity-val">${uxPct.toFixed(1)}%</div>
        <div class="mc-progress-track"><div class="mc-progress-fill" style="width:${Math.min(100, uxPct)}%"></div></div>
        <div style="font-size:11px;color:var(--muted)">Desktop 1440px &amp; Mobile 390px</div>
      </div>
      <div class="mc-parity-tile">
        <div class="mc-parity-label">REA Coverage &amp; Clean-Room</div>
        <div class="mc-parity-val" style="color:${m.clean_room_verified ? 'var(--green)' : 'var(--red)'}">${m.clean_room_verified ? '🛡️ PASS' : '⛔ FAIL'}</div>
        <div style="font-size:11.5px;color:var(--muted)">REA Coverage: <strong>${reaCov.toFixed(1)}%</strong></div>
        <div style="font-size:11px;color:var(--muted)">0 gọi API gốc · Archetype: <code>${esc(pf.archetype || 'detecting')}</code></div>
      </div>
    </div>

    <div class="grid grid-2" style="margin-top:12px">
      <div class="card" style="background:var(--bg);margin:0">
        <h4 style="margin:0 0 8px;font-size:12.5px">🧠 CEO Brief &amp; Kiến trúc Clean-Room</h4>
        <div style="font-size:12px;line-height:1.55;color:var(--text)">
          ${esc(sum.ceo_brief || 'CEO sẽ tự sinh sơ đồ tổ chức và bản kế hoạch tổng thể ngay sau pha Discovery REA.')}
        </div>
        ${sum.architecture_summary ? `<div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--border);font-size:11.5px;color:var(--muted)"><strong>Architecture:</strong> ${esc(sum.architecture_summary)}</div>` : ''}
        ${pf.iframe_url ? `<div style="margin-top:8px;font-size:11.5px;color:var(--cyan)">🔎 Phát hiện iframe ứng dụng thực: <code class="mono">${esc(pf.iframe_url)}</code></div>` : ''}
        ${m.status === 'completed'
          ? `<form id="mc-reopen-form" class="mc-inline-form" style="margin-top:10px">
               <input id="mc-reopen-input" type="text" class="input-dark" placeholder="Phát hiện điểm UX chưa giống mẫu? Nhập góp ý để mở lại &amp; chạy vòng vá ngay..." />
               <button type="submit" class="btn btn-xs btn-primary" id="mc-reopen-btn">🔁 Mở lại &amp; Vá UX</button>
             </form>`
          : `<form id="mc-directive-form" class="mc-inline-form" style="margin-top:10px">
               <input id="mc-directive-input" type="text" class="input-dark" placeholder="Gửi chỉ thị bổ sung cho CEO (tùy chọn — không làm gián đoạn vòng lặp)..." />
               <button type="submit" class="btn btn-xs btn-primary">Gửi CEO</button>
             </form>`}
      </div>

      <div class="card" style="background:var(--bg);margin:0">
        <h4 style="margin:0 0 8px;font-size:12.5px">
          ${m.status === 'completed' && !topGaps.length
            ? '✅ Kiểm định phát hành (0 lỗi tồn đọng)'
            : `🎯 Lỗ hổng ưu tiên cho vòng cải thiện kế tiếp (${topGaps.length})`}
        </h4>
        <div style="display:flex;flex-direction:column;gap:6px;max-height:190px;overflow:auto">
          ${topGaps.length
            ? topGaps.map((g, i) => `<div style="font-size:11.5px;padding:6px 8px;border:1px solid var(--border);border-radius:6px;background:var(--bg2)"><strong class="mono">#${i + 1}</strong> ${esc(g)}</div>`).join('')
            : (m.status === 'completed'
                ? '<div style="font-size:12px;padding:8px 10px;border:1px solid rgba(63,185,80,0.35);border-radius:6px;background:rgba(63,185,80,0.08);color:var(--green)">✅ Sạch 0 lỗi runtime/console/UX · Đã vượt Zero-Defect Release Gate (99%+ · Clean-Room · Anti-Stub · Production Build).</div>'
                : '<div style="font-size:12px;color:var(--muted)">Chưa có gap nào được ghi nhận từ hội đồng kiểm chứng.</div>')}
          ${residualNotes.length
            ? `<div style="margin-top:4px;padding-top:6px;border-top:1px dashed var(--border)">
                 <div style="font-size:11px;color:var(--muted);margin-bottom:4px">📝 Ghi chú phần &lt;1% / môi trường ngoài (không chặn phát hành):</div>
                 ${residualNotes.map((n) => `<div style="font-size:11px;padding:4px 7px;border-radius:5px;background:var(--bg2);color:var(--muted);margin-bottom:4px">• ${esc(n)}</div>`).join('')}
               </div>`
            : ''}
        </div>
      </div>
    </div>
  `;
}

function renderModelBadge(gateway, modelName) {
  const gw = gateway || 'auto';
  const m = String(modelName || '').trim();
  if (!m) {
    return `<span class="mono" style="font-size:10.5px">⚡ ${esc(gw)}</span>`;
  }
  const low = m.toLowerCase();
  const color = low.includes('carbon')
    ? 'var(--purple, #a371f7)'
    : low.includes('hydrogen')
      ? 'var(--cyan, #39c5cf)'
      : low.includes('neon')
        ? 'var(--accent, #58a6ff)'
        : 'var(--yellow, #d29922)';
  return `<span class="mono" style="font-size:10.5px;display:inline-flex;align-items:center;gap:4px;flex-wrap:wrap">⚡ ${esc(gw)} <span style="padding:1px 6px;border-radius:999px;border:1px solid ${color};color:${color};font-size:10px;font-weight:600">${esc(m)}</span></span>`;
}

function renderTabOrgHtml(detail) {
  const agents = detail.agents || [];
  const gateways = state.verifiedGateways || [];
  const gwOpts = gateways.map((g) => `<option value="${esc(g.adapter_id)}">${esc(g.adapter_id)}</option>`).join('') || '<option value="codex_local">codex_local</option>';

  return `
    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:10px">
      <div style="font-size:12px;color:var(--muted)">
        Các vai trò được phân bổ cố định đa họ model (<strong>neon · carbon · hydrogen · codex</strong>) để vừa phản biện chéo độc lập vừa chia tải quota; nếu 1 model/cổng hết quota hoặc lỗi sẽ tự động failover sang họ/cổng dự phòng.
      </div>
    </div>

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
              <span>${a.can_vote ? `🗳️ Vote ×${a.voting_weight}` : '🔧 Executor'} · ✓${a.tasks_completed || 0}</span>
            </div>
          </div>
        `).join('')}
      </div>
    ` : `
      <div style="padding:18px;border:1px dashed var(--border);border-radius:9px;text-align:center;color:var(--muted);font-size:12px">
        Sơ đồ tổ chức AI sẽ được CEO tự sinh ngay khi Mission đi qua pha <strong>Discovery REA → Org Bootstrap</strong>.
      </div>
    `}

    <form id="mc-spawn-agent-form" class="mc-inline-form" style="margin-top:12px;padding-top:12px;border-top:1px solid var(--border)">
      <input id="mc-ag-role" type="text" class="input-dark" style="flex:0 1 170px" placeholder="role_key (vd: search_perf_eng)" required />
      <input id="mc-ag-name" type="text" class="input-dark" style="flex:0 1 200px" placeholder="Tên vai trò hiển thị" required />
      <select id="mc-ag-dept" class="input-dark" style="flex:0 1 150px">
        <option value="engineering">engineering</option>
        <option value="verification">verification (Vote)</option>
        <option value="reverse_engineering">reverse_engineering</option>
        <option value="data_synth">data_synth</option>
      </select>
      <select id="mc-ag-gw" class="input-dark" style="flex:0 1 140px">${gwOpts}</select>
      <input id="mc-ag-charter" type="text" class="input-dark" placeholder="Nhiệm vụ chuyên trách..." />
      <button type="submit" class="btn btn-xs btn-primary">+ Tuyển Specialist</button>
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
    <div class="card" style="background:var(--bg);margin:0 0 12px">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <div>
          <strong style="font-size:13px">🗳️ Quy tắc Đồng thuận Tự động: &gt; ${thresh.toFixed(0)}% trọng số đồng ý → Tự duyệt (không cần người bấm)</strong>
          <div style="font-size:11.5px;color:var(--muted);margin-top:2px">
            Hội đồng gồm CEO, Team Lead, REA Analyst, Independent QA/E2E, UX 99% Critic và Clean-Room Auditor (Clean-Room lỗi sẽ tự phủ quyết).
          </div>
        </div>
        ${latestTally
          ? pill(`${passed ? '✓ AUTO-APPROVED' : '↻ REVISE'} · ${score.toFixed(1)}%`, passed ? 'var(--green)' : 'var(--yellow)')
          : pill('Chưa có phiên biểu quyết', 'var(--muted)')}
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
        <thead><tr><th>Vai trò</th><th>Cổng Model</th><th>Loại đề xuất</th><th>Phiếu</th><th>Trọng số / Tin cậy</th><th>Lập luận</th></tr></thead>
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

function renderTabObligationsHtml(detail) {
  const obs = detail.obligations || [];
  const cats = ['all', 'clean_room', 'multi_user', 'route', 'user_flow', 'api_contract', 'ux_visual', 'commercial'];
  const filtered = state.obligationFilter === 'all' ? obs : obs.filter((o) => o.category === state.obligationFilter);

  return `
    <div class="cp-history-filters" style="margin-bottom:10px">
      ${cats.map((c) => {
        const cnt = c === 'all' ? obs.length : obs.filter((o) => o.category === c).length;
        return `<button type="button" class="cp-filter-btn ${state.obligationFilter === c ? 'active' : ''}" data-mc-ob-filter="${esc(c)}">${esc(c)} (${cnt})</button>`;
      }).join('')}
    </div>
    <div class="table-wrap">
      <table class="cp-runs-table">
        <thead><tr><th>Obligation Key</th><th>Nhóm</th><th>Mô tả</th><th>Trạng thái</th><th>Parity</th><th>1440 / 390</th></tr></thead>
        <tbody>
          ${filtered.map((o) => {
            const col = o.status === 'verified' ? 'var(--green)' : (o.status === 'implemented' ? 'var(--accent)' : (o.status === 'gap' || o.status === 'blocked' ? 'var(--red)' : 'var(--muted)'));
            return `
              <tr>
                <td class="mono" style="font-size:11px"><strong>${esc(o.obligation_key)}</strong><div style="color:var(--muted);font-size:10px">${esc(o.source_evidence)}</div></td>
                <td><span class="tag">${esc(o.category)}</span></td>
                <td style="font-size:11.5px">${esc(o.title)}</td>
                <td>${pill(o.status, col)}</td>
                <td class="mono" style="font-size:11.5px">${Number(o.parity_score_pct || 0).toFixed(1)}%</td>
                <td class="mono" style="font-size:11px;color:var(--muted)">${Number(o.desktop_score_pct || 0).toFixed(0)}% / ${Number(o.mobile_score_pct || 0).toFixed(0)}%</td>
              </tr>
            `;
          }).join('') || '<tr><td colspan="6" style="text-align:center;color:var(--muted)">Chưa có obligation nào trong bộ lọc này.</td></tr>'}
        </tbody>
      </table>
    </div>
  `;
}

function renderTabTimelineHtml(detail) {
  const iters = detail.iterations || [];
  const events = detail.events || [];
  return `
    <h4 style="margin:0 0 8px;font-size:12.5px">🔁 Các vòng cải thiện (${iters.length})</h4>
    <div class="table-wrap" style="margin-bottom:14px">
      <table class="cp-runs-table">
        <thead><tr><th>Vòng</th><th>Mục tiêu</th><th>Parity (Func/UX)</th><th>Clean-Room</th><th>Đồng thuận</th><th>Commit</th></tr></thead>
        <tbody>
          ${iters.map((it) => `
            <tr>
              <td class="mono"><strong>#${it.iteration_number}</strong></td>
              <td style="font-size:11.5px;max-width:320px">${esc(it.objective)}</td>
              <td class="mono" style="font-size:11.5px"><strong>${Number(it.overall_parity_pct || 0).toFixed(1)}%</strong> (${Number(it.functional_parity_pct || 0).toFixed(0)}/${Number(it.ux_parity_pct || 0).toFixed(0)})</td>
              <td>${pill(it.clean_room_passed ? 'PASS' : 'FAIL', it.clean_room_passed ? 'var(--green)' : 'var(--red)')}</td>
              <td>${pill(`${Number(it.consensus_score_pct || 0).toFixed(1)}%`, it.consensus_passed ? 'var(--green)' : 'var(--yellow)')}</td>
              <td class="mono" style="font-size:11px">${esc(it.artifacts?.commit_sha || '—')}</td>
            </tr>
          `).join('') || '<tr><td colspan="6" style="text-align:center;color:var(--muted)">Chưa chạy vòng cải thiện nào.</td></tr>'}
        </tbody>
      </table>
    </div>

    <h4 style="margin:0 0 8px;font-size:12.5px">📜 Nhật ký sự kiện trực tiếp (${events.length})</h4>
    <div class="mc-event-list">
      ${events.map((ev) => `
        <div class="mc-event-row sev-${esc(ev.severity)}">
          <span class="mono" style="color:var(--muted);flex-shrink:0">${esc(fmtShortTime(ev.created_at))}</span>
          <span class="tag" style="flex-shrink:0">${esc(ev.agent_role)}</span>
          <span style="flex:1">${esc(ev.message)}</span>
        </div>
      `).join('') || '<div style="color:var(--muted);font-size:12px">Chưa có sự kiện nào.</div>'}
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
  const isAwaiting = m.status === 'awaiting_resources';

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
            ${pill(m.clean_room_verified ? '🛡️ Clean-Room 0 Origin API' : '⛔ Clean-Room Violation', m.clean_room_verified ? 'var(--green)' : 'var(--red)')}
          </div>
          <div class="mc-detail-meta mono">
            <span>URL: ${esc(m.resolved_url || m.target_url)}</span>
            <span>· Workspace: ${esc(m.project_slug)}</span>
            <span>· Chrome: ${esc(m.chrome_profile)}</span>
            ${(() => {
              const bb = m.summary?.blackbox_auth || m.preflight?.blackbox_login || null;
              if (m.preflight?.blackbox_login_queued && m.status === 'preflight') {
                return '<span>· Auth: 🤖 Đang chạy Blackbox Login...</span>';
              }
              if (bb?.ok) {
                const obTag = Number(bb.onboarding_steps_completed || 0) > 0 ? ` + Onboard(${bb.onboarding_steps_completed})` : '';
                const lbl = bb.authenticated ? `🔐 ${bb.auth_method || 'authenticated'}${obTag}${bb.account_email ? ' (' + bb.account_email + ')' : ''}` : '🌐 Public OK';
                return `<span>· Auth: ${esc(lbl)}</span>`;
              }
              if (bb && !bb.ok) {
                return `<span>· Auth: ⚠️ ${esc(bb.verdict || 'BLOCKED')}</span>`;
              }
              return '';
            })()}
            <span>· Tokens: ${Number(m.total_tokens || 0).toLocaleString()}</span>
          </div>
        </div>
        <div class="mc-detail-actions">
          ${!isTerminal && !isPaused && !isAwaiting ? `<button type="button" class="btn btn-xs btn-primary" id="mc-act-step" ${m.worker_active ? 'disabled' : ''}>⚡ Chạy 1 vòng ngay</button>` : ''}
          ${!isTerminal ? `<button type="button" class="btn btn-xs" id="mc-act-blackbox-login" ${m.worker_active ? 'disabled' : ''}>🔐 Blackbox Login</button>` : ''}
          ${m.status === 'completed' ? `<button type="button" class="btn btn-xs btn-primary" id="mc-act-reaudit-rerun">🔄 Kiểm toán thật &amp; Chạy lại 99%</button>` : ''}
          ${isPaused ? `<button type="button" class="btn btn-xs btn-primary" id="mc-act-resume">${Number(m.iteration_count || 0) >= Number(m.max_iterations || 120) ? '▶ Tiếp tục (+40 vòng)' : '▶ Tiếp tục'}</button>` : ''}
          ${!isTerminal && !isPaused ? `<button type="button" class="btn btn-xs" id="mc-act-pause">⏸ Tạm dừng</button>` : ''}
          ${!isTerminal && !isPaused ? `<button type="button" class="btn btn-xs" id="mc-act-preflight" ${m.worker_active ? 'disabled' : ''}>🔍 Quét lại Preflight</button>` : ''}
          ${!isTerminal ? `<button type="button" class="btn btn-xs" style="color:var(--red);border-color:rgba(248,81,73,.4)" id="mc-act-cancel">⏹ Hủy</button>` : ''}
        </div>
      </div>

      ${renderPreflightBannerHtml(detail)}
      ${renderPhaseStepperHtml(detail)}

      <div class="mc-tabs">
        <button type="button" class="mc-tab ${state.activeTab === 'overview' ? 'active' : ''}" data-mc-tab="overview">📊 Tổng quan &amp; 99% Parity</button>
        <button type="button" class="mc-tab ${state.activeTab === 'org' ? 'active' : ''}" data-mc-tab="org">🏢 Tổ chức AI (${(detail.agents || []).length})</button>
        <button type="button" class="mc-tab ${state.activeTab === 'consensus' ? 'active' : ''}" data-mc-tab="consensus">🗳️ Đồng thuận &gt;${Number(m.consensus_threshold_pct || 80).toFixed(0)}% (${(detail.consensus_votes || []).length})</button>
        <button type="button" class="mc-tab ${state.activeTab === 'obligations' ? 'active' : ''}" data-mc-tab="obligations">📋 REA Obligations (${(detail.obligations || []).length})</button>
        <button type="button" class="mc-tab ${state.activeTab === 'timeline' ? 'active' : ''}" data-mc-tab="timeline">📜 Vòng lặp &amp; Nhật ký (${(detail.iterations || []).length})</button>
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
    state.launcherCollapsed = !state.launcherCollapsed;
    render();
  });

  root.querySelector('#mc-create-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const btn = root.querySelector('#mc-launch-submit');
    const target_url = root.querySelector('#mc-target-url')?.value.trim() || '';
    const title = root.querySelector('#mc-title')?.value.trim() || '';
    const authMode = root.querySelector('#mc-auth-mode')?.value || 'auto';
    const gmailAccount = root.querySelector('#mc-gmail-account')?.value.trim() || '';
    const horizon_hours = Number(root.querySelector('#mc-horizon')?.value || 168);
    const chrome_profile = root.querySelector('#mc-chrome-profile')?.value || 'auto';
    const target_parity_pct = Number(root.querySelector('#mc-target-parity')?.value || 99);
    const consensus_threshold_pct = Number(root.querySelector('#mc-consensus')?.value || 80);
    if (!target_url) return;
    if (btn) {
      btn.disabled = true;
      btn.textContent = '⏳ Đang quét Preflight...';
    }
    const authConfig = {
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
        window.toast?.(`🚀 Đã khởi tạo Mission: ${data.mission.title}`, 'var(--green)');
        await refreshMissionData();
        state.onMutated?.();
      } else {
        window.toast?.(`❌ ${data?.error || 'Tạo mission thất bại'}`, 'var(--red)');
      }
    } finally {
      if (btn && btn.isConnected) {
        btn.disabled = false;
        btn.textContent = '🚀 Quét Preflight & Chạy';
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
        ? '🤖 Đã kích hoạt Blackbox Auto-Login trên Chrome (xem trực tiếp ở mục Đang chạy bên dưới)'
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
              ? `🪟 Đã tách window mới trong Chrome '${profile}' — hãy đăng nhập trang đích rồi bấm Xác nhận`
              : `🌐 Đã mở Chrome Profile '${profile}' — hãy đăng nhập trang đích rồi bấm Xác nhận`)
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
      body: JSON.stringify({ auto_step: true }),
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
      btnEl.textContent = '⏳ Đang mở lại & kiểm toán...';
    }
    try {
      const { data } = await mcApi(`/api/missions/${encodeURIComponent(mid)}/reopen`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ feedback: '', auto_step: true }),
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
        btnEl.textContent = '🔄 Kiểm toán thật & Chạy lại 99%';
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
      btn.textContent = '⏳ Đang mở lại...';
    }
    try {
      const { data } = await mcApi(`/api/missions/${encodeURIComponent(mid)}/reopen`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ feedback, auto_step: true }),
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
        btn.textContent = '🔁 Mở lại & Vá UX';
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
      btn.textContent = '⏳ Đang build & gắn domain...';
    }
    try {
      const { data } = await mcApi(`/api/missions/${encodeURIComponent(mid)}/deploy`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ subdomain, attach_mexxai_tunnel: Boolean(subdomain) }),
      });
      if (data?.ok) {
        const liveUrl = data.deployment?.url || '';
        window.toast?.(`🚀 Đã khởi chạy live: ${liveUrl}`, 'var(--green)');
        await refreshMissionData();
        state.onMutated?.();
      } else {
        window.toast?.(`❌ ${data?.error || 'Deploy thất bại'}`, 'var(--red)');
      }
    } finally {
      if (btn && btn.isConnected) {
        btn.disabled = false;
        btn.textContent = '🔄 Rebuild & Deploy lại';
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
