// Resource Intelligence. Registry, slots and Radar share one data refresh.
const state = {
  activeTab: 'overview',
  radarSubTab: 'radar',  // radar | watchlist | arena | autoselect
  radarSource: 'all',
  intel: null,
  labs: null,
  labsProject: '',
  labsStatus: '',
  reviewsFilter: { q: '', policy_state: '', domain: '' },
  filteredReviews: null,
  batchResult: null,
  goalResult: null,
  driftCtx: null,
  driftExpanded: false,
  driftSubmitting: false,
  intakeBanner: null, // { tone, text, repoUrl, targetTab }
  busy: false,
};

function esc(v) {
  return String(v ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function safeUrl(u) {
  const s = String(u || '').trim();
  return /^https?:\/\//i.test(s) ? s : '#';
}

function fmtNum(n) {
  if (n == null || Number.isNaN(Number(n))) return '—';
  const v = Number(n);
  if (v >= 1_000_000) return (v / 1_000_000).toFixed(1) + 'M';
  if (v >= 1_000) return (v / 1_000).toFixed(1) + 'K';
  return String(v);
}

function fmtShortIso(iso) {
  const s = String(iso || '').trim();
  if (!s) return '';
  return s.slice(0, 16).replace('T', ' ');
}

function showToast(msg, color) {
  if (typeof window.toast === 'function') {
    window.toast(msg, color);
  }
}

async function riApi(url, opts = {}) {
  const { timeoutMs = 0, ...fetchOpts } = opts || {};
  const headers = {
    'X-SF-Requested-With': 'SoftwareFactory',
    ...(fetchOpts.headers || {}),
  };
  let timer = null;
  if (timeoutMs > 0 && !fetchOpts.signal && typeof AbortController === 'function' && typeof setTimeout === 'function') {
    const controller = new AbortController();
    fetchOpts.signal = controller.signal;
    timer = setTimeout(() => controller.abort(), timeoutMs);
  }
  try {
    const resp = await fetch(url, { ...fetchOpts, headers });
    const data = await resp.json().catch(() => ({ ok: false, error: `HTTP ${resp.status}` }));
    if (resp.status === 401) {
      window.location.href = '/login';
      throw new Error('Unauthorized');
    }
    return { ok: resp.ok && data.ok !== false, status: resp.status, data };
  } catch (err) {
    if (err && err.name === 'AbortError') {
      throw new Error('Hết thời gian chờ phản hồi từ server');
    }
    throw err;
  } finally {
    if (timer !== null && typeof clearTimeout === 'function') clearTimeout(timer);
  }
}

function kzPill(label, tone = '', title = '') {
  const titleAttr = title ? ` title="${esc(title)}"` : '';
  return `<span class="kz-pill ${tone}"${titleAttr}>${esc(label)}</span>`;
}

function statusPill(status) {
  const s = String(status || 'unknown');
  if (s === 'promoted' || s === 'completed') return kzPill(s, 'is-ok');
  if (s === 'trial_passed' || s === 'discovered') return kzPill(s, 'is-accent');
  if (s === 'safety_failed' || s === 'failed') return kzPill(s, 'is-err');
  if (s === 'lost_arena' || s === 'rejected' || s === 'stale' || s === 'partial') return kzPill(s, 'is-warn');
  return kzPill(s);
}

function tierPill(tier) {
  const t = String(tier || '');
  if (!t) return '';
  if (t === 'slot_benchmark') return kzPill('slot_benchmark', 'is-ok');
  if (t === 'unit_tests' || t === 'skill_verified') return kzPill(t, 'is-cyan');
  if (t === 'cli_exec') return kzPill('cli_exec', 'is-accent');
  if (t === 'syntax_only') return kzPill('syntax_only', 'is-warn');
  return kzPill(t, 'is-err');
}

function axisBadge(axis) {
  const a = String(axis || 'time').toLowerCase();
  const map = { space: ['Space', 'is-cyan'], time: ['Time', 'is-warn'], energy: ['Energy', 'is-ok'] };
  const [lbl, tone] = map[a] || [a.toUpperCase(), ''];
  return kzPill(lbl, tone);
}

function policyStatePill(ps) {
  const p = String(ps || '').toLowerCase();
  if (!p) return '';
  if (p === 'eligible') return kzPill('eligible', 'is-ok');
  if (p === 'revalidation_required') return kzPill('cần xác minh lại', 'is-warn');
  if (p === 'operational_retry') return kzPill('thử lại mạng', 'is-warn');
  if (p === 'study_only') return kzPill('study-only', 'is-cyan');
  if (p === 'hard_exclusion') return kzPill('bị chặn', 'is-err');
  return kzPill(p);
}

function licenseTriagePill(lt) {
  if (!lt || typeof lt !== 'object') return '';
  const spdx = String(lt.spdx_id || '').trim();
  if (!spdx) return '';
  const needs = lt.requires_human_review === true;
  const sigs = Array.isArray(lt.signals) ? lt.signals.join(', ') : '';
  const label = needs ? `${spdx} · duyệt tay` : spdx;
  const tone = lt.non_commercial_signal ? 'is-err' : (needs ? 'is-warn' : 'is-ok');
  return kzPill(label, tone, sigs || lt.tier || '');
}

function hostFitPill(hf) {
  if (!hf || typeof hf !== 'object') return '';
  const fit = String(hf.apple_silicon_fit || '');
  const mode = String(hf.automation_mode || '');
  if (!fit && !mode) return '';
  const fitLabel = fit === 'explicit_arm64_signal'
    ? 'M4 arm64'
    : fit === 'cuda_or_windows_only'
      ? 'CUDA/Win only'
      : 'M4 unknown';
  const tone = fit === 'explicit_arm64_signal' ? 'is-ok' : (fit === 'cuda_or_windows_only' ? 'is-err' : '');
  const detail = mode && mode !== 'unknown' ? `${fitLabel} · ${mode}` : fitLabel;
  const sigs = Array.isArray(hf.runtime_signals) ? hf.runtime_signals.join(', ') : '';
  return kzPill(detail, tone, sigs ? `Heuristic: ${sigs}` : 'Heuristic only (0-disk)');
}

function pinDriftPill(status) {
  const s = String(status || '');
  if (s === 'aligned') return kzPill('pin khớp HEAD', 'is-ok');
  if (s === 'behind_head') return kzPill('pin cũ hơn HEAD', 'is-warn');
  if (s === 'local_archive') return kzPill('local archive');
  return kzPill('unpinned / pkg pin', 'is-cyan');
}

export function renderHealthBanner() {
  const host = document.getElementById('ri-health-banner');
  if (!host) return;
  const d = state.intel || {};
  const barrier = d.intelligence?.deploy_barrier || null;
  const art = d.artifact_integrity || d.intelligence?.artifact_integrity || null;
  const alerts = [];
  if (barrier && (barrier.cycles_paused || barrier.recovery_required || barrier.status === 'failed')) {
    const err = barrier.last_error ? ` · ${barrier.last_error}` : '';
    const retries = barrier.retry_count ? ` (retry ${barrier.retry_count})` : '';
    alerts.push(
      `Deploy barrier đang ở trạng thái <code>${esc(barrier.status || 'unknown')}</code>${esc(retries)}${esc(err)} — các chu kỳ sàng lọc/tự động đang tạm dừng để bảo vệ an toàn DB.`
    );
  }
  if (art && art.ok === false) {
    const bad = Object.entries(art.artifacts || {})
      .filter(([, v]) => v && v.ok === false)
      .map(([k, v]) => `${k}:${v.status || 'invalid'}`)
      .join(', ');
    alerts.push(
      `Runtime-docs integrity fail-closed (${esc(bad || 'mismatch')}). Chạy <code>sf resources --bootstrap</code> để tái tạo từ SQLite.`
    );
  }
  if (!alerts.length) {
    host.style.display = 'none';
    host.innerHTML = '';
    return;
  }
  host.style.display = 'block';
  host.innerHTML = `
    <div style="display:flex;flex-direction:column;gap:4px">
      <strong style="color:var(--red);font-size:12.5px">Cảnh báo vận hành Resource Intelligence</strong>
      ${alerts.map((msg) => `<div style="font-size:12px">${msg}</div>`).join('')}
    </div>
  `;
}

function syncProjectSelector() {
  const sel = document.getElementById('ri-intake-project');
  if (!sel) return;
  const prev = sel.value || '';
  const slugs = new Set();
  const winProjs = Array.isArray(window.projects) ? window.projects : [];
  for (const p of winProjs) {
    if (p && p.status === 'active' && p.name && p.name !== 'factory') slugs.add(String(p.name));
  }
  const labItems = (state.labs?.items || state.intel?.project_labs?.items || []);
  for (const it of labItems) {
    if (it && it.project_slug && it.project_slug !== 'factory') slugs.add(String(it.project_slug));
  }
  const sorted = Array.from(slugs).sort();
  sel.innerHTML = `<option value="">Factory (Global)</option>` +
    sorted.map((s) => `<option value="${esc(s)}">${esc(s)}</option>`).join('');
  if (prev && sorted.includes(prev)) sel.value = prev;
}

const RADAR_SOURCE_META = {
  github: { label: 'GitHub', tone: 'is-cyan' },
  hackernews: { label: 'Hacker News', tone: 'is-warn' },
  huggingface: { label: 'HuggingFace', tone: 'is-ok' },
  arxiv: { label: 'arXiv', tone: 'is-accent' },
};

function radarSourcePill(source) {
  const k = String(source || '').toLowerCase();
  const m = RADAR_SOURCE_META[k] || { label: source || 'other', tone: '' };
  return kzPill(m.label, m.tone);
}

function renderIntakeBanner() {
  const host = document.getElementById('ri-intake-status');
  if (!host) return;
  const b = state.intakeBanner;
  if (!b) {
    host.style.display = 'none';
    host.innerHTML = '';
    return;
  }
  host.style.display = 'flex';
  host.className = `ri-intake-status ${b.tone || ''}`;
  host.innerHTML = `
    <div class="ri-intake-status-text">${esc(b.text)}</div>
    <div class="ri-intake-status-actions">
      ${b.targetTab ? `<button type="button" class="btn btn-xs" id="ri-intake-jump-btn">Xem kết quả →</button>` : ''}
      ${!b.pending ? `<button type="button" class="btn btn-xs" id="ri-intake-dismiss-btn" aria-label="Đóng thông báo">✕</button>` : ''}
    </div>
  `;
  host.querySelector('#ri-intake-jump-btn')?.addEventListener('click', () => {
    switchTab(b.targetTab, b.targetSubTab ? { subTab: b.targetSubTab } : {});
  });
  host.querySelector('#ri-intake-dismiss-btn')?.addEventListener('click', () => {
    state.intakeBanner = null;
    renderIntakeBanner();
  });
}

function renderTabsBar() {
  const host = document.getElementById('res-intel-tabs');
  if (!host) return;
  const d = state.intel || {};
  const slots = Array.isArray(d.slot_matrix) ? d.slot_matrix : [];
  const bps = Array.isArray(d.blueprints) ? d.blueprints : [];
  const wl = Array.isArray(d.watchlist) ? d.watchlist : [];
  const kr = d.knowledge_radar || {};
  const krTotal = Number(kr.total_items || (Array.isArray(kr.items) ? kr.items.length : 0) || 0);
  const regMeta = (window.resData && window.resData.meta) || {};
  const regHighLev = regMeta.high_leverage_count != null ? regMeta.high_leverage_count : (regMeta.total || 0);

  const tools = ['registry','slots','labs','blueprints','radar'];
  const mainTab = tools.includes(state.activeTab) ? 'registry' : state.activeTab;
  const labsTotal = state.labs?.total ?? d.project_labs?.total ?? 0;
  const tabs = [
    { id: 'overview', label: 'Tổng quan' },
    { id: 'registry', label: 'Tài nguyên', count: regHighLev },
    { id: 'learning', label: 'AI đang học', count: d.intelligence?.coverage.analyzed },
    { id: 'history', label: 'Lịch sử' },
  ];
  const subtabs = [
    { id: 'registry', label: 'Tài nguyên', count: regHighLev },
    { id: 'slots', label: 'Capability Slots', count: slots.length },
    { id: 'labs', label: 'Project Labs', count: labsTotal },
    { id: 'blueprints', label: 'Blueprints', count: bps.length },
    { id: 'radar', label: 'Radar & Watchlist', count: krTotal + wl.length || null },
  ];

  const cs = d.cache_stats || null;
  const cacheHits = cs ? (cs.cache_hits || 0) + (cs.not_modified_304 || 0) : 0;

  host.innerHTML = `
    <div class="ri-tabs-bar">
      <div class="kz-tabs" role="tablist" aria-label="Khu vực Resources" style="border-bottom:none;padding:0;background:transparent">
        ${tabs.map((t) => `
          <button type="button" role="tab" aria-selected="${mainTab === t.id ? 'true' : 'false'}" class="kz-tab ${mainTab === t.id ? 'is-active' : ''}" data-ri-tab="${t.id}">
            ${esc(t.label)}${t.count != null ? ` <span class="kz-tab-count mono">${t.count}</span>` : ''}
          </button>
        `).join('')}
      </div>
      <div class="mono ri-quota-meta">
        ${cs ? `
          <span title="GitHub API ETag 304 Cache trên WD_BLACK">
            ${cs.github_token_active ? 'GitHub Token ✓' : 'Chưa có GH Token'}
            ${cs.rate_limit_remaining != null ? ` · Quota ${cs.rate_limit_remaining}` : ''}
            ${cacheHits > 0 ? ` · 304 Cache ${cacheHits}` : ''}
          </span>
        ` : ''}
      </div>
    </div>
  `;
  if (mainTab === 'registry') {
    host.innerHTML += '<div class="ri-tabs-bar">' + subtabs.map(t =>
      `<button type="button" data-ri-tab="${t.id}" aria-pressed="${state.activeTab===t.id}" class="btn btn-sm ${state.activeTab===t.id?'btn-primary':''}">${esc(t.label)} · ${t.count || 0}</button>`).join('') + '</div>';
  }
  host.querySelectorAll('[data-ri-tab]').forEach((btn) => {
    btn.addEventListener('click', () => switchTab(btn.dataset.riTab));
  });
}

function renderDriftBanner() {
  const host = document.getElementById('res-drift-bar');
  if (!host) return;
  const alerts = (state.intel && state.intel.drift_alerts) || (window.resData && window.resData.meta && window.resData.meta.drift_alerts) || [];
  if (!alerts.length) {
    host.style.display = 'none';
    host.innerHTML = '';
    return;
  }
  const visible = state.driftExpanded ? alerts : alerts.slice(0, 4);
  const hiddenCnt = Math.max(0, alerts.length - visible.length);
  host.style.display = 'flex';
  host.innerHTML = `
    <div style="display:flex;flex-direction:column;gap:8px;width:100%">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
        <strong style="color:var(--yellow);font-size:12.5px">Cảnh báo Drift &amp; Security (${alerts.length})</strong>
        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
          <button type="button" class="btn btn-xs" id="ri-drift-rescan-btn" title="Quét lại manifest/lockfile của các dự án để cập nhật cảnh báo Drift">Quét lại</button>
          ${alerts.length > 4 ? `<button type="button" class="btn btn-xs" id="ri-drift-toggle-btn">${state.driftExpanded ? 'Thu gọn' : `Xem tất cả (+${hiddenCnt})`}</button>` : ''}
        </div>
      </div>
      <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
        ${visible.map((a, idx) => {
          const col = a.severity === 'critical' || a.severity === 'high' ? 'var(--red)' : 'var(--yellow)';
          const canFix = (Array.isArray(a.affected_projects) && a.affected_projects.length > 0) || a.kind === 'version_drift' || a.kind === 'security_advisory' || a.kind === 'archived';
          return `
            <span style="display:inline-flex;align-items:center;gap:3px;max-width:100%">
              <button type="button" class="btn btn-xs" style="border-color:${col};color:${col}" data-ri-open-res="${esc(a.id)}" title="Xem chi tiết ${esc(a.name)}">${esc(a.name)}: ${esc(a.message)}</button>
              ${canFix ? `<button type="button" class="btn btn-xs" style="border-color:${col};color:${col};padding:2px 6px" data-ri-fix-idx="${idx}" title="Mở Playbook nâng cấp / vá ${esc(a.name)}">Fix</button>` : ''}
            </span>
          `;
        }).join('')}
      </div>
    </div>
  `;
  host.querySelector('#ri-drift-rescan-btn')?.addEventListener('click', () => {
    runDriftCheck({ enrich: false, btnId: 'ri-drift-rescan-btn' });
  });
  host.querySelector('#ri-drift-toggle-btn')?.addEventListener('click', () => {
    state.driftExpanded = !state.driftExpanded;
    renderDriftBanner();
  });
  host.querySelectorAll('[data-ri-open-res]').forEach((btn) => {
    btn.addEventListener('click', () => {
      switchTab('registry');
      if (typeof window.showResDetail === 'function') window.showResDetail(btn.dataset.riOpenRes);
    });
  });
  host.querySelectorAll('[data-ri-fix-idx]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const a = visible[Number(btn.dataset.riFixIdx)];
      if (!a) return;
      openDriftFixModal({
        resourceId: a.id,
        kind: a.kind,
        targetProject: (a.affected_projects && a.affected_projects[0] && a.affected_projects[0].project) || '',
      });
    });
  });
}

function renderSlotsTab() {
  const host = document.getElementById('res-tab-slots');
  if (!host) return;
  const d = state.intel || {};
  const slots = Array.isArray(d.slot_matrix) ? d.slot_matrix : [];
  const backends = Array.isArray(d.backend_registry) ? d.backend_registry : [];
  const bm = d.backend_metrics || {};
  const upstreamLabels = {
    review: 'Có commit mới',
    current: 'Đúng commit mới nhất',
    unavailable: 'Chưa kiểm tra upstream',
  };

  host.innerHTML = `
    <div class="card ri-table-card" style="margin-bottom:14px">
      <div class="ri-card-head">
        <div>
          <h3 style="margin:0">Capability Slot Matrix</h3>
          <div class="ri-card-sub">Mỗi nhóm có tối đa một công cụ chính và hai dự phòng. Điểm mặc định có thể chưa qua Arena.</div>
        </div>
        <span class="mono kz-subbar-hint">${slots.length} slots · Anti-Entropy auto</span>
      </div>
      <div class="table-wrap">
        <table class="ri-table">
          <thead>
            <tr>
              <th>Capability Slot</th>
              <th>Active Champion</th>
              <th style="width:100px;text-align:right">Arena</th>
              <th style="width:190px">Runtime &amp; Evidence</th>
              <th style="width:200px">Fallback</th>
            </tr>
          </thead>
          <tbody>
            ${slots.map((s) => {
              const p = s.active_champion || s.preferred || s.primary;
              if (!p) return `<tr><td class="mono">${esc(s.slot_key)}</td><td colspan="4">Chưa có công cụ đủ điều kiện.</td></tr>`;
              const blockedPrimary = s.blocked_primary && s.blocked_primary.resource_id !== p.resource_id ? s.blocked_primary : null;
              const fb = (s.fallbacks || []).filter(x => x.resource_id !== p.resource_id);
              const ev = p.evidence || {};
              const statusNote = s.active_reason === 'fallback_due_to_unavailable_primary'
                ? 'Đang dùng dự phòng (primary tạm chặn)'
                : (s.active_champion || s.preferred)
                  ? 'Đang hoạt động'
                  : 'Chưa sẵn sàng';
              return `
                <tr>
                  <td>
                    <div class="ri-res-head">
                      ${axisBadge(s.axis_focus)}
                      <strong class="mono" style="font-size:12px">${esc(s.slot_key)}</strong>
                    </div>
                    <div class="ri-res-desc">${esc(s.display_name || s.description)}</div>
                  </td>
                  <td>
                    ${p.repo_url
                      ? `<a href="${esc(safeUrl(p.repo_url))}" target="_blank" rel="noopener noreferrer" style="font-weight:600;color:var(--text)">${esc(p.display_name || p.resource_id)}</a>`
                      : `<strong>${esc(p.display_name || p.resource_id || 'empty')}</strong>`}
                    <div class="mono ri-res-meta" style="margin-top:3px">
                      ${esc(p.install_path || 'Chưa có đường dẫn')}
                    </div>
                    <div class="ri-res-desc">${esc(statusNote)}</div>
                  </td>
                  <td style="text-align:right">
                    <div class="mono" style="font-size:15px;font-weight:700;color:var(--green)">${Number(p.arena_score || 0).toFixed(1)}</div>
                    <div class="mono" style="font-size:10px;color:var(--muted)">/100</div>
                  </td>
                  <td>
                    <div class="mono" style="font-size:11.5px;color:var(--text)">
                      ${p.execution_ms != null ? `${p.execution_ms}ms` : '—'} · ${Number(p.footprint_kb || 0).toFixed(0)}KB · ${p.dependency_count ?? 0} deps
                    </div>
                    ${ev.verification_tier ? `<div style="margin-top:4px">${tierPill(ev.verification_tier)}</div>` : ''}
                    <div class="ri-res-desc">${esc(p.evidence_status || 'Chưa xác minh')} · ${Number(p.usage_count||0)} tác vụ / 30 ngày</div>
                  </td>
                  <td style="font-size:12px">
                    ${blockedPrimary ? `<div class="mono" style="color:var(--yellow);margin-bottom:3px" title="Primary trong DB đang bị chặn bởi cổng an toàn/benchmark">Primary tạm chặn: ${esc(blockedPrimary.resource_id)} (${esc(blockedPrimary.evidence_status || 'unavailable')})</div>` : ''}
                    ${fb.map(x=>`<div class="mono">${esc(x.resource_id)} · ${x.available ? "Sẵn sàng" : esc(x.evidence_status || "Chờ thử")}</div>`).join("") || (blockedPrimary ? '' : '—')}
                    ${s.retired_count ? `<div class="mono" style="color:var(--muted);font-size:10.5px;margin-top:2px">${s.retired_count} retired</div>` : ''}
                  </td>
                </tr>
              `;
            }).join('') || '<tr><td colspan="5" style="text-align:center;color:var(--muted);padding:24px">Chưa có Capability Slot nào.</td></tr>'}
          </tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <div class="ri-card-head" style="margin-bottom:10px">
        <div>
          <h3 style="margin:0">Mission Backend Registry</h3>
          <div class="ri-card-sub">
            ${bm.missions
              ? `${Number(bm.integrated)}/${Number(bm.missions)} Mission tích hợp · ${Number(bm.coverage_pct)}% coverage · ${Number(bm.trials || 0)} trials · ${Number(bm.cache_hits || 0)} cache hits`
              : 'Các repo backend đã được Mission tự kiểm chứng & tích hợp.'}
          </div>
        </div>
        <span class="mono kz-subbar-hint">${backends.length} repos · upstream auto 6h</span>
      </div>
      ${backends.length ? `
        <div class="kz-list" style="border:1px solid var(--border);border-radius:8px;background:var(--bg)">
          ${backends.map((b) => `
            <details class="ri-backend-item">
              <summary class="ri-backend-summary">
                <span class="mono" style="font-weight:600">${esc(b.repo)}@${esc(String(b.sha || '').slice(0, 8))}</span>
                <span class="ri-backend-tags">
                  ${kzPill(b.archetype || 'backend', 'is-cyan')}
                  ${kzPill(b.runtime || b.kind || 'service')}
                  ${b.license ? kzPill(b.license) : ''}
                  ${b.upstream === 'review' ? kzPill(upstreamLabels.review, 'is-warn') : kzPill(upstreamLabels[b.upstream] || upstreamLabels.unavailable)}
                </span>
              </summary>
              <div class="ri-backend-body mono">
                <div>Tích hợp thành công: ${Number(b.successes || 0)} · Tự xây lại: ${Number(b.fallbacks || 0)}${b.mean_trial_ms != null ? ` · Trial TB: ${Number(b.mean_trial_ms)}ms` : ''}${b.mean_mission_tokens ? ` · Token TB: ${fmtNum(b.mean_mission_tokens)}` : ''}</div>
                ${(b.routes || []).length ? `<div style="margin-top:4px;color:var(--muted)">Routes: ${esc(b.routes.join(' · '))}</div>` : ''}
              </div>
            </details>
          `).join('')}
        </div>
      ` : '<div class="kz-empty">Chưa có kết quả backend từ Mission hoàn tất.</div>'}
    </div>
  `;
}

function renderBlueprintsTab() {
  const host = document.getElementById('res-tab-blueprints');
  if (!host) return;
  const d = state.intel || {};
  const bps = Array.isArray(d.blueprints) ? d.blueprints : [];

  const modeBadge = (m) => {
    if (m === 'drop_in_tool') return kzPill('drop_in_tool', 'is-ok');
    if (m === 'hybrid_fork_or_learn') return kzPill('hybrid', 'is-cyan');
    return kzPill('pattern_blueprint', 'is-accent');
  };

  host.innerHTML = `
    <div class="ri-section-intro">
      <span>Tự động trích xuất kiến trúc 0-Disk từ các repo nổi bật &amp; link bạn gửi — AI tự rút ra áp dụng khi gặp bài toán tương tự.</span>
      <span class="mono kz-subbar-hint">${bps.length} blueprints</span>
    </div>

    <div class="grid grid-2">
      ${bps.map((bp) => `
        <div class="card ri-bp-card">
          <div class="ri-bp-head">
            <div style="min-width:0">
              <a href="${esc(safeUrl(bp.repo_url))}" target="_blank" rel="noopener noreferrer" class="ri-bp-title">${esc(bp.repo_full_name)}</a>
              <div class="mono ri-res-meta" style="margin-top:2px">★ ${fmtNum(bp.stars)} · ${esc(bp.language || 'Multi')} · ${esc(bp.license || '—')}</div>
            </div>
            ${modeBadge(bp.reuse_mode)}
          </div>
          <div class="ri-bp-summary">${esc(bp.summary)}</div>
          ${componentCard(bp.repo_full_name)}
          ${(bp.architecture_layers || []).length ? `
            <div style="display:flex;gap:4px;flex-wrap:wrap;margin-bottom:8px">
              ${bp.architecture_layers.map((l) => kzPill(l, 'is-cyan')).join('')}
            </div>
          ` : ''}
          ${(bp.borrowable_patterns || []).length ? `
            <div style="font-size:12px;margin-bottom:8px">
              <div class="ri-mini-k">Pattern học &amp; áp dụng lại</div>
              <ul class="ri-bp-list">
                ${bp.borrowable_patterns.slice(0, 4).map((p) => `<li>${esc(p)}</li>`).join('')}
              </ul>
            </div>
          ` : ''}
          ${(bp.future_feature_hooks || []).length ? `
            <div style="display:flex;gap:4px;flex-wrap:wrap;margin-bottom:6px">
              ${bp.future_feature_hooks.slice(0, 7).map((h) => `<span class="tag">${esc(h)}</span>`).join('')}
            </div>
          ` : ''}
          ${(bp.avoid_copying || []).length ? `
            <div class="ri-bp-guard">Guardrail: ${esc(bp.avoid_copying[0])}</div>
          ` : ''}
          <div class="ri-bp-foot mono">
            <span>${esc(bp.kb_doc_path || '—')}</span>
            <span>Tham khảo kiến trúc</span>
          </div>
        </div>
      `).join('') || `
        <div class="card" style="grid-column:1/-1;text-align:center;color:var(--muted);padding:32px">
          Chưa có Blueprint nào. Dán link một repo GitHub hay ở thanh phía trên (hoặc bấm Star trên GitHub) — hệ thống sẽ tự phân tích kiến trúc 0-Disk và lưu tại đây.
        </div>
      `}
    </div>
  `;
}

function renderRadarTab() {
  const host = document.getElementById('res-tab-radar');
  if (!host) return;
  const d = state.intel || {};
  const kr = d.knowledge_radar || {};
  const krItems = Array.isArray(kr.items) ? kr.items : [];
  const krCounts = kr.sources_counts || {};
  const krTotal = Number(kr.total_items || krItems.length || 0);
  const wl = Array.isArray(d.watchlist) ? d.watchlist : [];
  const cands = Array.isArray(d.direct_code_candidates) ? d.direct_code_candidates : [];
  const runs = (Array.isArray(d.recent_runs) ? d.recent_runs : []).filter((run) => !run.dry_run);
  const coverage = d.arena_coverage || {};
  const total = Number(coverage.total ?? cands.length);
  const autoSel = d.auto_selections || {};
  const recentAuto = Array.isArray(autoSel.recent) ? autoSel.recent : [];
  const brief = String(d.tooling_brief_preview || '');
  const briefTok = Number(d.tooling_brief_tokens_est || 0);
  const aiIndexPath = String(d.ai_index_md_path || '/Volumes/WD_BLACK/System/SoftwareFactory/runtime-docs/AI_TOOLING_INDEX.md');

  const subTabs = [
    { id: 'radar', label: 'Tech Radar', count: krTotal },
    { id: 'watchlist', label: 'Idea Watchlist', count: wl.length },
    { id: 'arena', label: 'Arena Pipeline', count: total },
    { id: 'autoselect', label: 'AI Auto-Select', count: Number(autoSel.total_count || 0) },
  ];
  const activeSub = subTabs.some((t) => t.id === state.radarSubTab) ? state.radarSubTab : 'radar';

  let bodyHtml = '';
  if (activeSub === 'radar') {
    const krSources = Array.from(new Set([
      ...Object.keys(RADAR_SOURCE_META).filter((k) => Number(krCounts[k] || 0) > 0),
      ...Object.keys(krCounts).filter((k) => Number(krCounts[k] || 0) > 0),
    ]));
    const activeSrc = state.radarSource === 'all' || krSources.includes(state.radarSource)
      ? state.radarSource
      : 'all';
    const filtered = activeSrc === 'all'
      ? krItems
      : krItems.filter((it) => String(it.source || '').toLowerCase() === activeSrc);

    bodyHtml = `
      <div class="card ri-table-card">
        <div class="ri-card-head">
          <div>
            <h3 style="margin:0">Multi-Source Tech Radar</h3>
            <div class="ri-card-sub">Tự thu thập mỗi 6h (0-token) từ GitHub, Hacker News, HuggingFace Papers và arXiv — tự nạp vào ngữ cảnh AI.</div>
          </div>
          <span class="mono kz-subbar-hint">${kr.last_updated_at ? `Cập nhật ${esc(fmtShortIso(kr.last_updated_at))}` : 'Đang chờ lượt quét đầu'}</span>
        </div>
        ${krSources.length ? `
          <div class="kz-subbar" style="padding:10px 14px">
            <div class="kz-filter-group" role="group" aria-label="Lọc nguồn Tech Radar">
              <button type="button" class="kz-filter-chip ${activeSrc === 'all' ? 'is-active' : ''}" data-ri-radar-src="all" aria-pressed="${activeSrc === 'all' ? 'true' : 'false'}">Tất cả <span class="mono">${krTotal}</span></button>
              ${krSources.map((src) => {
                const lbl = (RADAR_SOURCE_META[src] && RADAR_SOURCE_META[src].label) || src;
                return `<button type="button" class="kz-filter-chip ${activeSrc === src ? 'is-active' : ''}" data-ri-radar-src="${esc(src)}" aria-pressed="${activeSrc === src ? 'true' : 'false'}">${esc(lbl)} <span class="mono">${Number(krCounts[src] || 0)}</span></button>`;
              }).join('')}
            </div>
            <span class="mono kz-subbar-hint">Hiển thị ${filtered.length}/${krTotal}</span>
          </div>
        ` : ''}
        <div class="kz-list ri-feed-scroll">
          ${filtered.map((it) => {
            const scoreNum = Number(it.score || 0);
            const dateLabel = fmtShortIso(it.published_at || it.last_seen_at).slice(0, 10);
            return `
              <div class="kz-row">
                <div class="kz-row-main">
                  <div class="kz-row-top">
                    ${radarSourcePill(it.source)}
                    <a href="${esc(safeUrl(it.url))}" target="_blank" rel="noopener noreferrer" style="font-weight:600;color:var(--text)">${esc(it.title)}</a>
                  </div>
                  ${it.summary ? `<div class="kz-row-sub">${esc(it.summary)}</div>` : ''}
                </div>
                <div class="kz-row-end">
                  <span class="mono kz-metric-meta">${scoreNum > 0 ? `▲ ${fmtNum(Math.round(scoreNum))}` : ''}${scoreNum > 0 && dateLabel ? ' · ' : ''}${esc(dateLabel)}</span>
                </div>
              </div>
            `;
          }).join('') || '<div class="kz-empty">Chưa có tín hiệu Tech Radar — hệ thống sẽ tự thu thập định kỳ mỗi 6h.</div>'}
        </div>
      </div>
    `;
  } else if (activeSub === 'watchlist') {
    bodyHtml = `
      <div class="card ri-table-card">
        <div class="ri-card-head">
          <div>
            <h3 style="margin:0">Track B · Idea Watchlist &amp; GitHub Stars</h3>
            <div class="ri-card-sub">Zero-clone · Tự động tổng hợp từ GitHub Scout 24h, Stars của bạn (6h) và link bạn gửi.</div>
          </div>
          <span class="mono kz-subbar-hint">${wl.length}/50 · ${esc(d.watchlist_md_path || '/Volumes/WD_BLACK/System/SoftwareFactory/runtime-docs/github-watchlist.md')}</span>
        </div>
        <div class="kz-list ri-feed-scroll">
          ${wl.map((w) => `
            <div class="kz-row">
              <div class="kz-row-main">
                <div class="kz-row-top">
                  <a href="${esc(safeUrl(w.repo_url))}" target="_blank" rel="noopener noreferrer" style="font-weight:600;color:var(--text)">${esc(w.repo_full_name)}</a>
                  <span class="mono kz-subbar-hint">★ ${fmtNum(w.stars)}${w.star_velocity > 0 ? ` (+${w.star_velocity})` : ''} · ${esc(w.language || '—')}</span>
                  ${w.future_trigger ? `<span class="kz-tag is-warn">${esc(w.future_trigger)}</span>` : ''}
                </div>
                <div class="kz-row-sub">${esc(w.why_useful || '—')}</div>
              </div>
            </div>
          `).join('') || '<div class="kz-empty">Chưa có repo nào trong Watchlist. Dán link repo hay ở trên hoặc bấm Star trên GitHub để tự nạp.</div>'}
        </div>
      </div>
    `;
  } else if (activeSub === 'arena') {
    bodyHtml = `
      <div class="card ri-table-card">
        <div class="ri-card-head">
          <div>
            <h3 style="margin:0">Track A · Sandbox Arena Pipeline</h3>
            <div class="ri-card-sub">
              ${runs.length
                ? `Lượt Scout gần nhất: ${esc(runs[0].status)} (${esc(runs[0].trigger_source)}) · ${esc(fmtShortIso(runs[0].started_at))} · ${runs[0].candidates_found || 0} repos, ${runs[0].arena_wins || 0} wins`
                : 'Tự động audit an toàn & benchmark đối đầu Champion trong Sandbox WD_BLACK — không cần duyệt tay.'}
            </div>
          </div>
          <span class="mono kz-subbar-hint">${coverage.execution_disabled ? "Chỉ kiểm tra tĩnh · " : ""}Đã kiểm tra an toàn ${Number(coverage.audited || 0)}/${total} · Đã chấm điểm ${Number(coverage.scored || 0)}/${total} · Hiển thị ${cands.length}/${total}</span>
        </div>
        <div class="table-wrap">
          <table class="ri-table">
            <thead>
              <tr>
                <th>Repository</th>
                <th style="width:180px">Target Slot</th>
                <th style="width:150px">Trạng thái</th>
                <th style="width:150px;text-align:right">Arena / Tier</th>
              </tr>
            </thead>
            <tbody>
              ${cands.map((c) => {
                const ar = c.arena_report || {};
                const sr = c.safety_report || {};
                const risk = sr.risk_level || '';
                const riskTone = risk === 'low' ? 'is-ok' : (risk === 'critical' || risk === 'high' ? 'is-err' : '');
                const score = ar.challenger_score != null ? Number(ar.challenger_score).toFixed(1) : '—';
                return `
                  <tr>
                    <td>
                      <div class="ri-res-head">
                        <a href="${esc(safeUrl(c.repo_url))}" target="_blank" rel="noopener noreferrer" style="font-weight:600;color:var(--text)">${esc(c.repo_full_name)}</a>
                        <span class="mono ri-res-meta">★ ${fmtNum(c.stars)}${c.star_velocity > 0 ? ` (+${c.star_velocity})` : ''} · ${esc(c.language || '—')} · ${esc(c.license || '—')}</span>
                      </div>
                      <div class="ri-res-desc">${esc((c.description || c.triage_reason || '').slice(0, 120))}</div>
                    </td>
                    <td>${c.slot_key ? kzPill(c.slot_key, 'is-cyan') : '<span style="color:var(--muted)">—</span>'}</td>
                    <td>
                      <div style="display:flex;gap:4px;flex-wrap:wrap">
                        ${statusPill(c.status)}
                        ${risk ? kzPill(`risk:${risk}`, riskTone) : ''}
                      </div>
                    </td>
                    <td style="text-align:right">
                      <div class="mono" style="font-weight:700">${score !== '—' ? `${score}/100` : '—'}</div>
                      <div style="margin-top:3px">${tierPill(ar.verification_tier || (ar.smoke && ar.smoke.verification_tier))}</div>
                    </td>
                  </tr>
                `;
              }).join('') || '<tr><td colspan="4" style="text-align:center;color:var(--muted);padding:24px">Chưa có lịch sử thử nghiệm Track A nào.</td></tr>'}
            </tbody>
          </table>
        </div>
      </div>
    `;
  } else {
    bodyHtml = `
      <div class="card" style="margin-bottom:12px">
        <div class="ri-card-head" style="margin-bottom:10px">
          <div>
            <h3 style="margin:0">AI Auto-Select Log</h3>
            <div class="ri-card-sub">Ghi nhận gợi ý đã đưa vào ngữ cảnh AI. Mỗi lượt gợi ý chưa xác nhận công cụ đã chạy thành công.</div>
          </div>
          <span class="mono kz-subbar-hint">${Number(autoSel.total_count || 0)} auto-picks · ${esc(aiIndexPath)}</span>
        </div>
        ${recentAuto.length ? `
          <div class="kz-list" style="border:1px solid var(--border);border-radius:8px;background:var(--bg);max-height:320px;overflow-y:auto">
            ${recentAuto.slice(0, 20).map((ev) => `
              <div class="kz-row">
                <div class="kz-row-main">
                  <div class="kz-row-top">
                    <strong>${esc(ev.resource_name || ev.resource_id)}</strong>
                    ${kzPill(ev.project_slug || 'factory', 'is-cyan')}
                    ${kzPill(ev.surface || 'chat')}
                  </div>
                  ${ev.query_snippet ? `<div class="kz-row-sub">"${esc(ev.query_snippet.slice(0, 96))}"</div>` : ''}
                </div>
                <div class="kz-row-end">
                  <span class="mono kz-metric-meta">${esc(fmtShortIso(ev.created_at))}</span>
                </div>
              </div>
            `).join('')}
          </div>
        ` : '<div class="kz-empty">Chưa có lượt AI tự chọn nào được ghi nhận.</div>'}
      </div>

      <details class="cp-history-details">
        <summary class="cp-history-summary">
          <div style="display:flex;align-items:center;gap:8px">
            <strong>AI Agent Tooling Brief (ngữ cảnh tự động nạp cho AI)</strong>
            ${kzPill(`~${briefTok} tok`, 'is-cyan')}
          </div>
          <span class="cp-history-chevron">▾</span>
        </summary>
        <div class="cp-history-body">
          <pre style="white-space:pre-wrap;font-size:11.5px;line-height:1.5;background:var(--bg);border:1px solid var(--border);border-radius:7px;padding:10px;max-height:340px;overflow:auto;margin:0">${esc(brief || '(Chưa có dữ liệu)')}</pre>
        </div>
      </details>
    `;
  }

  host.innerHTML = `
    <div class="ri-subtab-bar" role="group" aria-label="Phân mục Radar & Watchlist">
      <div class="kz-filter-group">
        ${subTabs.map((t) => `
          <button type="button" class="kz-filter-chip ${activeSub === t.id ? 'is-active' : ''}" data-ri-radar-sub="${t.id}" aria-pressed="${activeSub === t.id ? 'true' : 'false'}">
            ${esc(t.label)} <span class="mono">${t.count}</span>
          </button>
        `).join('')}
      </div>
    </div>
    ${bodyHtml}
  `;

  host.querySelectorAll('[data-ri-radar-sub]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.radarSubTab = btn.dataset.riRadarSub || 'radar';
      renderRadarTab();
    });
  });
  host.querySelectorAll('[data-ri-radar-src]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.radarSource = btn.dataset.riRadarSrc || 'all';
      renderRadarTab();
    });
  });
}

function reviewForRepo(url) {
  const key = String(url || '').trim().toLowerCase().replace(/^https?:\/\/(?:www\.)?github\.com\//, '')
    .split(/[?#]/)[0].replace(/\/$/, '').replace(/\.git$/, '');
  return state.intel?.intelligence?.reviews?.find(row => row.repo.toLowerCase() === key);
}

function componentCard(url) {
  const row = reviewForRepo(url);
  const body = row && componentReview(row);
  if (!body) return '';
  const items = componentItems(row.ai);
  const counts = kind => items.filter(x => x.decision === kind).length;
  return `<details style="margin:12px 0;line-height:1.55">
    <summary style="cursor:pointer"><b>Phân tích mã nguồn</b> · ${esc(row.sha.slice(0,10))}<br>
    ${counts('adapt')} đáng áp dụng · ${counts('study')} cần nghiên cứu · ${counts('avoid')} nên tránh</summary>
    <p>${esc(row.ai.purpose)}</p><p>${esc(row.ai.risk)}</p>${body}</details>`;
}

function updateComponentDetail() {
  const host = document.getElementById('ri-component-detail');
  if (!host) return;
  const open = host.querySelector('details')?.open;
  host.innerHTML = componentCard(host.dataset.repoUrl);
  const rendered = host.querySelector('details');
  if (open && rendered) rendered.open = true;
}

function validLocation(ai,x) {
  return x && Number.isSafeInteger(x.line) && x.line > 0 && typeof x.path === 'string' &&
    x.path.split('/').every(part => /^[a-zA-Z0-9_@+-][a-zA-Z0-9_@+.-]*$/.test(part)) &&
    ai.samples.includes(x.path);
}

function componentItems(ai) {
  return ai.components.filter(x => validLocation(ai,x) && ['adapt','study','avoid'].includes(x.decision));
}

function sourceLink(r,x) {
  const url = 'https://github.com/'+r.repo+'/blob/'+r.sha+'/'+x.path.split('/').map(encodeURIComponent).join('/')+'#L'+x.line;
  return `<a class="mono" href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(x.path)}:${x.line}</a>`;
}

function componentReview(r) {
  const ai = r.ai;
  if (r.decision !== 'screened' || ai?.version !== 2 || ai.adapter !== 'agy_local' ||
      ai.sha !== r.sha || !/^[a-f0-9]{40}$/.test(r.sha) || !/^[\w.-]+\/[\w.-]+$/.test(r.repo) ||
      !Array.isArray(ai.samples) || !Array.isArray(ai.components) || !ai.reviewed_lines) return '';
  const items = componentItems(ai);
  const scope = `${ai.samples.length}/${ai.eligible_files} tệp · ${ai.reviewed_lines} dòng · ${ai.calls} lượt AGY`;
  const sections = [['adapt','Đáng áp dụng'],['study','Cần nghiên cứu'],['avoid','Nên tránh']].map(([kind,label]) => {
    const group = items.filter(x => x.decision === kind);
    if (!group.length) return '';
    return `<section><h4>${label} (${group.length})</h4>${group.map(x => {
      return `<article style="border-top:1px solid var(--border);padding:10px 0;overflow-wrap:anywhere">
        ${sourceLink(r,x)}${validLocation(ai,x.crosscheck)?' · Đối chiếu '+sourceLink(r,x.crosscheck):''}
        <p>${esc(x.mechanism)}</p><p><b>Lý do</b> · ${esc(x.reason)}</p>
        <p><b>Khuyến nghị</b> · ${esc(x.application)}</p><p><b>Phép thử</b> · ${esc(x.test)}</p></article>`;
    }).join('')}</section>`;
  }).join('');
  return `<p class="ri-card-sub">${esc(scope)} · Giữ ${items.length}/${esc(ai.proposed)} nhận xét sau phản biện.
    Phân tích tĩnh, chưa chạy kiểm thử.</p>${sections || '<p>Chưa có cơ chế nào đủ bằng chứng trong mẫu đã đọc.</p>'}`;
}

function renderIntelligence() {
  const host = document.getElementById('res-intelligence-panel');
  if (!host) return;
  const tab = state.activeTab;
  host.hidden = !['overview','learning','history'].includes(tab);
  if (host.hidden) return;
  const d = state.intel || {};
  const v = d.intelligence;
  if (!v) {
    host.textContent = 'Chưa tải được báo cáo tài nguyên.';
    return;
  }
  const date = value => value ? new Date(value).toLocaleString('vi-VN', {dateStyle:'short', timeStyle:'short'}) : 'Chưa chạy';
  const table = (title, columns, rows) => `<section class="card ri-table-card"><div class="ri-card-head"><strong>${esc(title)}</strong></div>
    <div style="overflow-x:auto"><table class="ri-table"><thead><tr>${columns.map(h=>`<th>${esc(h)}</th>`).join('')}</tr></thead>
    <tbody>${rows.map(row=>`<tr>${row.map(x=>`<td>${esc(x)}</td>`).join('')}</tr>`).join('') ||
    `<tr><td colspan="${columns.length}">Chưa có dữ liệu.</td></tr>`}</tbody></table></div></section>`;
  if (tab === 'history') {
    const aiCadence = v.ai_interval_hours && v.ai_interval_hours !== 6
      ? (v.ai_interval_hours < 1 ? `${Math.round(v.ai_interval_hours * 60)} phút` : `${v.ai_interval_hours} giờ`)
      : '6 giờ';
    const labels = {ai:`Phân tích AI · ${aiCadence}`, demand:'Tìm theo nhu cầu · 6 giờ', screen:'Sàng lọc · 6 giờ', weekly:'Dọn dẹp · 7 ngày',feedback:'Đối chiếu kết quả · 30 phút'};
    host.innerHTML = table('Chu kỳ gần nhất', ['Tác vụ','Lần thử','Thành công gần nhất','Chi tiết'],
      v.cycles.filter(r=>r.kind!=='ai_budget').map(r=>[labels[r.kind] || r.kind,date(r.last_attempt),date(r.last_success),
        Object.entries(r.report).map(([k,x])=>k+' '+x).join(' · ') || 'Không có mục đến hạn'])) +
      table('Lịch sử các chu kỳ', ['Tác vụ','Bắt đầu','Hoàn tất','Kết quả','Chi tiết'],
        (v.history||[]).map(r=>[labels[r.kind]||r.kind,date(r.started_at),date(r.finished_at),r.succeeded?'Đạt':'Lỗi',
          Object.entries(r.report||{}).map(([k,x])=>k+' '+x).join(' · ')])) +
      table('Lịch sử tìm repo', ['Bắt đầu','Trạng thái','Repo','Số lượt Arena','Lỗi'],
        (d.recent_runs||[]).map(r=>[date(r.started_at),r.dry_run?'Chạy thử':r.status,r.candidates_found,r.summary?.arena_results?.length || 0,r.error]));
    return;
  }
  const c = v.coverage;
  const budget = v.cycles.find(r=>r.kind==="ai_budget");
  const calls = budget && new Date(budget.last_attempt).toDateString()===new Date().toDateString() ? budget.report.calls : 0;
  const sourceCalls = calls && !v.ai_explicit_limit ? Number(budget.report.source_calls || 0) : 0;
  const a = d.arena_coverage || {};
  const active = (d.slot_matrix || []).filter(s=>s.active_champion || s.preferred).length;
  const labels = {screened:'Đã sàng lọc',blocked:'Đã chặn',license_review:'Chờ xác minh giấy phép',archived:'Đã lưu trữ',incomplete:'Đang chờ dữ liệu'};
  const expanded = new Set(Array.from(host.querySelectorAll('details[open]'), el=>el.dataset.repo));
  const useServerFilter = tab === 'learning' && state.filteredReviews && (state.reviewsFilter.q || state.reviewsFilter.policy_state);
  const reviewRows = useServerFilter ? (state.filteredReviews.items || []) : v.reviews.slice(0, tab === 'overview' ? 5 : 200);
  const reviewTotalCount = useServerFilter ? Number(state.filteredReviews.total || 0) : Number(c.total || 0);
  const records = reviewRows.map(r=>{
    const ai = r.ai || {};
    const e = r.evidence || {};
    const lt = r.license_triage || e.license_triage || null;
    const hf = r.host_fit || e.host_fit || null;
    const fields = [['Mục đích',ai.purpose],['Kiến trúc',ai.architecture],['Rủi ro',ai.risk],['Phép thử đề xuất',ai.proposed_test],
      ['Nguồn phân tích',ai.at ? [ai.adapter === 'agy_local' ? 'agy CLI' : ai.adapter, ai.model, ai.fallback_from ? 'dự phòng' : ''].filter(Boolean).join(' · ') : ''],
      ['Mẫu đã đọc',ai.at && !ai.reviewed_lines ? (ai.samples || []).length+' tệp · '+(ai.issues_read||0)+' issue' : ''],
      ['Cảnh báo',e.truncated ? 'GitHub trả thiếu cây tệp. Tạm loại khỏi lựa chọn tự động.' : (e.flags||[]).join(', ')],['Thử lại',r.retry_at && date(r.retry_at)]];
    const pills = [
      r.policy_state ? policyStatePill(r.policy_state) : '',
      lt ? licenseTriagePill(lt) : '',
      hf ? hostFitPill(hf) : '',
    ].filter(Boolean).join(' ');
    return `<details data-repo="${esc(r.repo)}" ${expanded.has(r.repo)?'open':''}>
      <summary><b>${esc(r.repo)}</b> · ${esc(labels[r.decision] || r.decision)} · ${esc(e.license || 'Chưa rõ giấy phép')}${ai.at?' · Có phân tích AI':''}${pills ? ` ${pills}` : ''}</summary>
      <div class="ri-card-sub">${esc(date(r.checked_at))} · ${esc(r.slot_key || r.track || 'Registry')} ·
      <a href="https://github.com/${esc(r.repo)}${r.sha?'/tree/'+esc(r.sha):''}" target="_blank" rel="noopener noreferrer">${esc(r.sha.slice(0,10) || 'GitHub')}</a></div>
      ${fields.filter(([,x])=>x).map(([k,x])=>`<p><b>${k}</b> · ${esc(x)}</p>`).join('')}${componentReview(r)}</details>`;
  }).join('');
  const reviewFilterBar = tab === 'learning' ? `
    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:10px 0 8px">
      <input type="search" id="ri-reviews-q" class="input-dark" style="min-width:220px;flex:1" placeholder="Lọc repo, license, domain, project lab..." value="${esc(state.reviewsFilter.q)}" />
      <div class="kz-filter-group" role="group" aria-label="Lọc trạng thái chính sách">
        ${[
          ['', 'Tất cả'],
          ['eligible', 'Eligible'],
          ['revalidation_required', 'Quá hạn 7d'],
          ['operational_retry', 'Thử lại mạng'],
          ['study_only', 'Study-only'],
          ['hard_exclusion', 'Bị chặn'],
        ].map(([val, lbl]) => `
          <button type="button" class="kz-filter-chip ${state.reviewsFilter.policy_state === val ? 'is-active' : ''}" data-ri-rev-ps="${esc(val)}">${esc(lbl)}</button>
        `).join('')}
      </div>
    </div>
  ` : '';
  const rp = d.registry_provenance || null;
  const rpLine = rp && rp.high_leverage && rp.all
    ? `<p class="ri-card-sub"><strong>Danh mục High-Leverage</strong> · ${esc(rp.high_leverage.total)}/${esc(rp.all.total)} tài nguyên (ẩn ${esc(rp.baseline_count ?? 0)} stack căn bản) · Quét ${esc(rp.scan_target_count ?? 0)} projects · Scanner ${esc(rp.high_leverage.observed)} · Ghi nhận ${esc(rp.high_leverage.recorded_evidence)} · Chưa dùng ${esc(rp.high_leverage.no_usage_evidence)} · Benchmark xác minh ${esc(rp.high_leverage.benchmarked)}${rp.high_leverage.unverified_trials ? ` (${esc(rp.high_leverage.unverified_trials)} trial thiếu duration_ms)` : ''}.</p>`
    : '';
  const metrics = [['Sàng lọc từ xa',c.checked+'/'+c.scope],['AI đã phân tích',c.analyzed],['Đã đọc mã nguồn',c.source_reviewed ?? '—'],['Cần xem giấy phép',c.licenses],
      ['Có điểm Arena', (a.scored||0)+'/'+(a.total||0)],['Nhóm sẵn sàng',active+'/'+(d.slot_matrix||[]).length],
      ['Tự động có kiểm chứng', v.automation_pct == null ? 'Chưa đủ dữ liệu' : v.automation_pct+'%']];
  host.innerHTML = (tab==='overview' ? `<div class="ri-summary-grid">${metrics.map(([k,x])=>
    `<div class="card"><div class="ri-card-sub">${k}</div><strong>${esc(x)}</strong></div>`).join('')}</div>
    ${rpLine}
    <p>${v.supply?.docker_trials?'Thử repo đã sàng lọc trong Docker cách ly. ':a.execution_disabled?'Đang khóa chạy mã bên ngoài. ':''}Sàng lọc từ xa và nhận xét AI không thay thế kiểm thử. ${v.preferred_adapter==='agy_local'?'Ưu tiên agy CLI. ':''}Hôm nay đã gọi AI ${Number(calls || 0)-sourceCalls}/${Number(v.ai_daily_limit ?? 16)} lượt.${sourceCalls ? ' Phân tích mã nguồn riêng ' + sourceCalls + ' lượt.' : ''} Có ${c.retries} mục cần thử lại, ${c.overdue} mục quá 7 ngày.</p>` : '') +
    (v.supply ? table('Thao tác ngoại tuyến · kiểm thử và sử dụng trong 7 ngày', ['Nhóm','Thao tác','Sẵn sàng','Thứ tự thử','Lượt dùng','Lỗi','Còn thiếu trong danh mục'],
      Object.entries(v.supply.actions||{}).map(([slot,x])=>[slot,x.operation,x.ready+'/3',
        x.providers.filter(y=>y.ready).map(y=>y.provider).join(', '),
        x.providers.reduce((s,y)=>s+y.uses,0),x.providers.reduce((s,y)=>s+y.failures,0),v.supply.reserve_gaps?.[slot]??"—"])) +
      table('Đối chứng cùng dữ liệu mẫu', ['Nhóm','Đối chứng','Phương án','Đúng','ms đối chứng','ms thử','Token đầu ra ước tính (gốc / thử)'],
        (v.supply.comparisons||[]).map(x=>[x.slot_key,x.reference,x.provider,x.correct+'/'+x.cases,
          Number(x.reference_ms).toFixed(3),Number(x.provider_ms).toFixed(3),x.reference_tokens_est+' / '+x.provider_tokens_est])) +
      table('Tìm kiếm theo yêu cầu',['Nhóm','Yêu cầu lúc','Trạng thái','Đã sàng lọc','Lỗi'],
        (v.supply.requests||[]).map(x=>[x.slot_key,date(x.requested_at),x.pending?'Đang chờ':'Đã tìm',x.result.screened,x.result.error||x.result.errors])) +
      table('Kết quả thử trong Docker',['Repo','Phiên bản','Kết quả','Số ca repo báo','Thời gian (ms)'],
        (v.supply.trials||[]).map(x=>[x.repo,x.sha.slice(0,12),x.verdict,x.report.reported_cases,x.report.duration_ms])) +
      (v.supply.trial_prefilter_excluded && Object.keys(v.supply.trial_prefilter_excluded).length
        ? `<p class="ri-card-sub">Loại sớm trước khi tải Docker: ${esc(Object.entries(v.supply.trial_prefilter_excluded).map(([k,n])=>k+' '+n).join(' · '))}.</p>` : '') : '') +
    table('Hiệu quả theo luồng trong 30 ngày', ['Luồng','Nhiệm vụ','Có gợi ý','Đã dùng','Đã kiểm chứng','Dùng đúng gợi ý','Chủ động chọn','Đúng và đạt','Tự động đạt','Chưa rõ can thiệp','Hoàn tác'],
      v.surfaces.map(r=>[r.surface,r.tasks,r.suggested,r.used,r.verified,r.matched,r.adopted,r.matched_verified,r.automated,r.manual_unknown,r.rollbacks])) +
    (tab==='learning' ? table('Bằng chứng theo tài nguyên trong 30 ngày',
      ['Dự án','Luồng','Tài nguyên','Gợi ý','Đọc','Chạy','Đạt','Thiếu kết quả','Từ chối','Có lợi ích'],
      (v.effectiveness||[]).map(r=>[r.project,r.surface,r.resource,r.suggested,r.patterns,r.executed,r.verified,r.gaps,r.rejected,r.benefits])) : '') +
    table('Nhu cầu trong 7 ngày', ['Nhóm năng lực','Lượt yêu cầu','Thiếu công cụ phù hợp'],
      (v.demand||[]).map(r=>[r.slot_key,r.requests,r.gaps])) +
    `<p class="ri-card-sub">${v.automated}/${v.tasks} nhiệm vụ dùng đúng gợi ý trong cùng lượt chạy, kiểm thử đạt, không can thiệp và không hoàn tác. Cột chủ động chọn loại lệnh kiểm thử bắt buộc. Nhóm unclassified chỉ đếm yêu cầu chưa phân loại.</p>
    <section class="card"><b>${tab==='overview'?'Repo mới và link đã gửi':'Đánh giá theo phiên bản'} · ${reviewRows.length}/${reviewTotalCount}</b>
    ${reviewFilterBar}
    ${records || '<p>Chưa có repo.</p>'}</section>`;
  if (tab === 'learning') {
    const qInput = host.querySelector('#ri-reviews-q');
    qInput?.addEventListener('change', () => {
      state.reviewsFilter.q = qInput.value.trim();
      loadFilteredReviews();
    });
    qInput?.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter') {
        ev.preventDefault();
        state.reviewsFilter.q = qInput.value.trim();
        loadFilteredReviews();
      }
    });
    host.querySelectorAll('[data-ri-rev-ps]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.reviewsFilter.policy_state = btn.dataset.riRevPs || '';
        loadFilteredReviews();
      });
    });
  }
}

export async function loadFilteredReviews() {
  const { q, policy_state, domain } = state.reviewsFilter;
  if (!q && !policy_state && !domain) {
    state.filteredReviews = null;
    renderIntelligence();
    return;
  }
  const qs = new URLSearchParams();
  if (q) qs.set('q', q);
  if (policy_state) qs.set('policy_state', policy_state);
  if (domain) qs.set('domain', domain);
  qs.set('limit', '50');
  try {
    const { ok, data } = await riApi('/api/resources/reviews?' + qs.toString(), { timeoutMs: 20000 });
    if (ok) {
      state.filteredReviews = data;
      renderIntelligence();
    }
  } catch (_) {}
}

export async function loadLabs() {
  const qs = new URLSearchParams();
  if (state.labsProject) qs.set('project', state.labsProject);
  if (state.labsStatus) qs.set('status', state.labsStatus);
  qs.set('limit', '100');
  try {
    const { ok, data } = await riApi('/api/resources/labs?' + qs.toString(), { timeoutMs: 20000 });
    if (ok && Array.isArray(data.items)) {
      state.labs = data;
      syncProjectSelector();
      if (state.activeTab === 'labs') renderLabsTab();
      renderTabsBar();
    }
  } catch (_) {}
}

export async function syncProjectLabs(projectSlug = '') {
  return runBusy('ri-labs-sync-btn', 'Đang đồng bộ...', async () => {
    const { ok, data } = await riApi('/api/resources/labs/sync', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(projectSlug ? { project_slug: projectSlug } : {}),
    });
    if (ok) {
      showToast(`Đã đồng bộ ${data.total_entries || 0} lab entries (${(data.synced_projects || []).length} projects)`);
      await loadLabs();
    } else {
      showToast('Đồng bộ Project Labs lỗi: ' + (data.error || 'Unknown'), 'var(--red)');
    }
  });
}

function renderLabsTab() {
  const host = document.getElementById('res-tab-labs');
  if (!host) return;
  const payload = state.labs || state.intel?.project_labs || { total: 0, items: [] };
  const items = Array.isArray(payload.items) ? payload.items : [];
  const projects = Array.from(new Set(items.map((x) => x.project_slug).filter(Boolean))).sort();
  host.innerHTML = `
    <div class="card ri-table-card">
      <div class="ri-card-head">
        <div>
          <h3 style="margin:0">Project Labs (configs/lab-registry.json · Read-only Metadata Bridge)</h3>
          <div class="ri-card-sub">Theo dõi các repo thử nghiệm ở dự án vệ tinh (VD: content-factory / VideoContent). Mọi lab repo mang chính sách <code>metadata_only</code>, không tự clone vào Factory Core.</div>
        </div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <select id="ri-labs-proj-filter" class="input-dark" style="height:28px;font-size:12px" aria-label="Lọc theo dự án">
            <option value="">Tất cả dự án</option>
            ${projects.map((p) => `<option value="${esc(p)}" ${state.labsProject === p ? 'selected' : ''}>${esc(p)}</option>`).join('')}
          </select>
          <button type="button" class="btn btn-sm" id="ri-labs-sync-btn">Đồng bộ Labs</button>
        </div>
      </div>
      <div class="table-wrap">
        <table class="ri-table">
          <thead>
            <tr>
              <th>Project / Lab</th>
              <th>GitHub Repo &amp; Pin Drift</th>
              <th style="width:130px">Trạng thái Lab</th>
              <th>License &amp; M4 Fit</th>
              <th style="width:140px">HEAD Review</th>
            </tr>
          </thead>
          <tbody>
            ${items.map((it) => {
              const repoLink = it.canonical_repo
                ? `<a href="${esc(safeUrl('https://github.com/' + it.canonical_repo))}" target="_blank" rel="noopener noreferrer" style="font-weight:600;color:var(--text)">${esc(it.canonical_repo)}</a>`
                : `<span class="mono" style="color:var(--muted)">${esc(it.repo_url || 'local-archive')}</span>`;
              const pinSha = it.pinned_sha ? `<span class="mono kz-subbar-hint">pin:${esc(it.pinned_sha.slice(0, 8))}</span>` : '';
              return `
                <tr>
                  <td>
                    <div>${kzPill(it.project_slug, 'is-cyan')} <strong>${esc(it.lab_slug)}</strong></div>
                    <div class="ri-res-desc">${esc(it.category || '')}${it.notes_sanitized ? ` · ${esc(it.notes_sanitized.slice(0, 100))}` : ''}</div>
                  </td>
                  <td>
                    <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">${repoLink} ${pinSha}</div>
                    <div style="margin-top:4px">${pinDriftPill(it.pin_drift_status)}</div>
                  </td>
                  <td>${statusPill(it.lab_status)}</td>
                  <td>
                    <div style="display:flex;gap:4px;flex-wrap:wrap">
                      ${licenseTriagePill(it.license_triage) || kzPill(it.license_declared || 'chưa rõ')}
                      ${hostFitPill(it.host_fit)}
                    </div>
                  </td>
                  <td>
                    <div class="mono" style="font-size:11.5px">${esc(it.head_decision || 'chưa sàng lọc')}</div>
                    ${it.head_sha ? `<div class="mono kz-subbar-hint">${esc(it.head_sha.slice(0, 8))}</div>` : ''}
                  </td>
                </tr>
              `;
            }).join('') || '<tr><td colspan="5" style="text-align:center;color:var(--muted);padding:24px">Chưa có project lab nào được đồng bộ. Bấm "Đồng bộ Labs" để quét configs/lab-registry.json.</td></tr>'}
          </tbody>
        </table>
      </div>
    </div>
  `;
  host.querySelector('#ri-labs-sync-btn')?.addEventListener('click', () => syncProjectLabs(state.labsProject));
  host.querySelector('#ri-labs-proj-filter')?.addEventListener('change', (ev) => {
    state.labsProject = ev.target.value || '';
    loadLabs();
  });
}

function renderBatchResults() {
  const host = document.getElementById('ri-batch-results');
  if (!host) return;
  const r = state.batchResult;
  if (!r) {
    host.innerHTML = '';
    return;
  }
  const items = Array.isArray(r.items) ? r.items : [];
  host.innerHTML = `
    <div class="ri-card-sub" style="margin-bottom:6px">
      Kết quả: <strong>${Number(r.succeeded || 0)}</strong> đạt · <strong>${Number(r.failed || 0)}</strong> lỗi/tạm hoãn
      ${r.quota_deferred ? ` · Quota deferred: ${Number(r.quota_deferred)}` : ''}
      ${r.replayed ? ' · (replayed idempotently)' : ''}
    </div>
    <div class="kz-list" style="border:1px solid var(--border);border-radius:6px;max-height:240px;overflow-y:auto">
      ${items.map((it) => `
        <div class="kz-row">
          <div class="kz-row-main">
            <div class="kz-row-top">
              <strong>${esc(it.repo || it.input || '—')}</strong>
              ${it.ok ? policyStatePill(it.policy_state || it.status) : kzPill(it.status || 'error', 'is-err')}
              ${licenseTriagePill(it.license_triage)}
              ${hostFitPill(it.host_fit)}
            </div>
            <div class="kz-row-sub">${esc(it.summary_vi || it.error || '')}</div>
          </div>
        </div>
      `).join('')}
    </div>
  `;
}

export async function ingestBatchRepos(rawText, { projectSlug = '', note = '', idempotencyKey = '' } = {}) {
  const text = String(rawText || '').trim();
  if (!text) {
    showToast('Dán ít nhất 1 link GitHub trước nhé', 'var(--yellow)');
    return;
  }
  const pslug = projectSlug || document.getElementById('ri-intake-project')?.value || '';
  const idem = idempotencyKey || ('ui-batch-' + Date.now() + '-' + Math.random().toString(36).slice(2, 8));
  return runBusy('ri-batch-submit-btn', 'Đang sàng lọc...', async () => {
    const { ok, data } = await riApi('/api/resources/ingest-batch', {
      method: 'POST',
      timeoutMs: 35000,
      headers: { 'Content-Type': 'application/json', 'Idempotency-Key': idem },
      body: JSON.stringify({
        text,
        note: String(note || '').trim(),
        project_slug: pslug,
        idempotency_key: idem,
      }),
    });
    if (!ok) {
      showToast('Batch Screen lỗi: ' + (data.error || 'Unknown'), 'var(--red)');
      return;
    }
    state.batchResult = data;
    renderBatchResults();
    showToast(`Batch Screen xong: ${data.succeeded || 0}/${data.total || 0} repo`);
  });
}

function renderGoalResults() {
  const host = document.getElementById('ri-goal-results');
  if (!host) return;
  const r = state.goalResult;
  if (!r) {
    host.innerHTML = '';
    return;
  }
  const labs = Array.isArray(r.project_lab_matches) ? r.project_lab_matches : [];
  const locals = Array.isArray(r.local_recommendations) ? r.local_recommendations : [];
  const gh = Array.isArray(r.github_candidates) ? r.github_candidates : [];
  host.innerHTML = `
    <div class="ri-card-sub" style="margin-bottom:6px">
      Query: <code class="mono">${esc(r.normalized_query || '')}</code>
      ${r.error ? ` · <span style="color:var(--yellow)">${esc(r.error)}</span>` : ''}
    </div>
    ${labs.length ? `
      <div style="margin-bottom:8px">
        <div style="font-weight:600;font-size:12px;margin-bottom:4px">Project Labs khớp (${labs.length})</div>
        ${labs.map((it) => `
          <div class="kz-row">
            <div class="kz-row-main">
              <div class="kz-row-top">
                ${kzPill(it.project_slug, 'is-cyan')} <strong>${esc(it.lab_slug)}</strong> ${statusPill(it.lab_status)} ${pinDriftPill(it.pin_drift_status)}
              </div>
              <div class="kz-row-sub">${esc(it.canonical_repo || it.repo_url || '')}</div>
            </div>
          </div>
        `).join('')}
      </div>
    ` : ''}
    ${locals.length ? `
      <div style="margin-bottom:8px">
        <div style="font-weight:600;font-size:12px;margin-bottom:4px">Champions &amp; Registry khớp (${locals.length})</div>
        ${locals.map((it) => `
          <div class="kz-row">
            <div class="kz-row-main">
              <div class="kz-row-top">${kzPill(it.source || 'local', 'is-ok')} <strong>${esc(it.name || it.id)}</strong></div>
              <div class="kz-row-sub">${esc(it.reason || '')}</div>
            </div>
          </div>
        `).join('')}
      </div>
    ` : ''}
    <div>
      <div style="font-weight:600;font-size:12px;margin-bottom:4px">GitHub Candidates (${gh.length})</div>
      ${gh.map((c) => {
        const pre = c.pre_audit || {};
        return `
          <div class="kz-row">
            <div class="kz-row-main">
              <div class="kz-row-top">
                <a href="${esc(safeUrl(c.repo_url))}" target="_blank" rel="noopener noreferrer" style="font-weight:600;color:var(--text)">${esc(c.repo_full_name)}</a>
                <span class="mono kz-subbar-hint">★ ${fmtNum(c.stars)}</span>
                ${licenseTriagePill(pre.license_triage)}
                ${hostFitPill(pre.host_fit)}
              </div>
              <div class="kz-row-sub">${esc((c.description || '').slice(0, 140))}</div>
            </div>
            <div class="kz-row-end">
              <button type="button" class="btn btn-xs" data-ri-goal-screen="${esc(c.repo_full_name)}">Screen</button>
            </div>
          </div>
        `;
      }).join('') || '<div class="kz-empty">Không có ứng viên GitHub mới nào khớp.</div>'}
    </div>
  `;
  host.querySelectorAll('[data-ri-goal-screen]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const repo = btn.dataset.riGoalScreen || '';
      const pslug = document.getElementById('ri-intake-project')?.value || '';
      ingestRepo(repo, '', pslug);
    });
  });
}

export async function searchByGoal(goalText, { projectSlug = '' } = {}) {
  const q = String(goalText || '').trim();
  if (!q) {
    showToast('Nhập mô tả mục tiêu cần tìm trước nhé', 'var(--yellow)');
    return;
  }
  const pslug = projectSlug || document.getElementById('ri-intake-project')?.value || '';
  return runBusy('ri-goal-submit-btn', 'Đang tìm...', async () => {
    const { ok, data } = await riApi('/api/resources/scout/goal', {
      method: 'POST',
      timeoutMs: 30000,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ goal: q, project_slug: pslug, run_pre_audit: true }),
    });
    if (!ok) {
      showToast('Tìm mục tiêu lỗi: ' + (data.error || 'Unknown'), 'var(--red)');
      return;
    }
    state.goalResult = data;
    renderGoalResults();
  });
}

function syncTabVisibility() {
  renderIntelligence();
  const isReg = state.activeTab === 'registry';
  const show = (id, visible) => {
    const el = document.getElementById(id);
    if (el) el.style.display = visible ? '' : 'none';
  };
  if (isReg) {
    const det = document.getElementById('res-detail');
    const cmp = document.getElementById('res-compare');
    const inSub = (det && det.style.display !== 'none') || (cmp && cmp.style.display !== 'none');
    if (!inSub) {
      show('res-controls', true);
      show('res-list', true);
    }
  } else {
    show('res-controls', false);
    show('res-list', false);
    show('res-detail', false);
    show('res-compare', false);
  }
  show('res-tab-slots', state.activeTab === 'slots');
  show('res-tab-labs', state.activeTab === 'labs');
  show('res-tab-blueprints', state.activeTab === 'blueprints');
  show('res-tab-radar', state.activeTab === 'radar');
}

function normalizeTab(tabId, opts = {}) {
  const t = String(tabId || 'registry').toLowerCase();
  if (t === 'discovery') return { tab: 'radar', subTab: opts.subTab || 'radar' };
  if (t === 'watchlist') return { tab: 'radar', subTab: opts.subTab || 'watchlist' };
  if (t === 'backends') return { tab: 'slots', subTab: null };
  if (['overview','learning','history','registry','slots','labs','blueprints','radar'].includes(t)) {
    return { tab: t, subTab: opts.subTab || null };
  }
  return { tab: 'registry', subTab: null };
}

export function switchTab(tabId, opts = {}) {
  const resolved = normalizeTab(tabId, opts);
  state.activeTab = resolved.tab;
  if (resolved.subTab) state.radarSubTab = resolved.subTab;
  renderTabsBar();
  syncTabVisibility();
  if (state.activeTab === 'slots') renderSlotsTab();
  else if (state.activeTab === 'labs') {
    renderLabsTab();
    if (!state.labs) loadLabs();
  }
  else if (state.activeTab === 'blueprints') renderBlueprintsTab();
  else if (state.activeTab === 'radar') renderRadarTab();
}

export async function refresh() {
  try {
    const { ok, data } = await riApi('/api/resources/intelligence', { timeoutMs: 30000 });
    if (ok) {
      state.intel = data;
      updateComponentDetail();
      syncProjectSelector();
      renderHealthBanner();
      renderTabsBar();
      renderDriftBanner();
      syncTabVisibility();
      if (state.activeTab === 'slots') renderSlotsTab();
      else if (state.activeTab === 'labs') renderLabsTab();
      else if (state.activeTab === 'blueprints') renderBlueprintsTab();
      else if (state.activeTab === 'radar') renderRadarTab();
    }
  } catch (_) {
    const host = document.getElementById('res-intelligence-panel');
    if (host) host.textContent = 'Lỗi cập nhật dữ liệu. Hệ thống sẽ tự thử lại.';
  }
}

function closeOverflowMenus() {
  document.querySelectorAll('details.ri-overflow-menu[open]').forEach((d) => d.removeAttribute('open'));
}

async function runBusy(btnId, busyText, fn) {
  closeOverflowMenus();
  state.busy = true;
  const btn = btnId ? document.getElementById(btnId) : null;
  const orig = btn ? btn.textContent : '';
  if (btn) {
    btn.disabled = true;
    if (busyText) btn.textContent = busyText;
  }
  try {
    return await fn();
  } finally {
    state.busy = false;
    if (btn) {
      btn.disabled = false;
      btn.textContent = orig;
    }
    if (typeof window.loadResources === 'function') await window.loadResources();
    else await refresh();
  }
}

export async function ingestRepo(repoUrl, note = '', projectSlug = '') {
  const cleaned = String(repoUrl || '').trim();
  if (!cleaned) {
    showToast('Dán link GitHub hoặc owner/repo trước nhé', 'var(--yellow)');
    return;
  }
  const pslug = String(projectSlug || document.getElementById('ri-intake-project')?.value || '').trim();
  const input = document.getElementById('ri-intake-input');
  state.intakeBanner = {
    tone: 'is-pending',
    pending: true,
    text: `Đang kiểm tra phiên bản, giấy phép và cấu trúc của ${cleaned}…`,
  };
  renderIntakeBanner();
  if (input) input.disabled = true;
  try {
    return await runBusy('ri-intake-submit-btn', 'Đang xử lý...', async () => {
      const payload = { repo_url: cleaned, note };
      if (pslug) payload.project_slug = pslug;
      const { ok, data } = await riApi('/api/resources/ingest', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (!ok) {
        state.intakeBanner = {
          tone: 'is-err',
          pending: false,
          text: `Không thể nạp ${cleaned}: ${data.error || 'URL GitHub không hợp lệ'}`,
        };
        renderIntakeBanner();
        showToast(state.intakeBanner.text, 'var(--red)');
        return;
      }
      if (input) input.value = '';
      const outcome = String(data.outcome || '');
      const tone = ['blocked','blocked_safety','license_review','archived','incomplete'].includes(outcome) ? 'is-err' : 'is-ok';
      const targetTab = 'learning';
      const targetSubTab = null;
      state.intakeBanner = {
        tone,
        pending: false,
        text: data.summary_vi || `Đã nạp ${data.repo_full_name || cleaned} vào pipeline tự động.`,
        targetTab,
        targetSubTab,
      };
      renderIntakeBanner();
      showToast(state.intakeBanner.text, tone === 'is-err' ? 'var(--red)' : undefined);
    });
  } finally {
    if (input) input.disabled = false;
  }
}

export async function syncStarred() {
  return runBusy('sync-stars-btn', 'Đang đồng bộ...', async () => {
    const { ok, data } = await riApi('/api/resources/sync-starred', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ limit: 30 }),
    });
    if (ok) {
      showToast(`Đã đồng bộ ${data.fetched || 0} repo starred (Track A: ${data.direct_code || 0}, Watchlist: ${data.watchlisted || 0})`);
    } else {
      showToast('Đồng bộ Stars lỗi: ' + (data.error || 'Unknown'), 'var(--red)');
    }
  });
}

export async function runDailyScout({ dryRun = false } = {}) {
  return runBusy('daily-scout-btn', dryRun ? 'Dry-Run...' : 'Đang quét...', async () => {
    const { ok, data } = await riApi('/api/resources/scout/run', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ dry_run: dryRun, max_arena_trials: 2 }),
    });
    if (ok) {
      const r = data.run || {};
      showToast(`Scout xong (${r.status}): ${r.candidates_found || 0} repo · Arena wins: ${r.arena_wins || 0}`);
    } else {
      showToast('Daily Scout lỗi: ' + (data.error || 'Unknown'), 'var(--red)');
    }
  });
}

export async function refreshKnowledgeRadar(limitPerSource = 8) {
  return runBusy('ri-menu-radar-btn', 'Đang làm mới...', async () => {
    const { ok, data } = await riApi('/api/resources/radar/refresh', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ limit_per_source: limitPerSource }),
    });
    if (ok) {
      showToast(`Tech Radar: +${data.upserted || 0} tín hiệu mới (tổng ${data.total_items || 0})`);
    } else {
      showToast('Làm mới Radar lỗi: ' + (data.error || 'Unknown'), 'var(--red)');
    }
  });
}

export async function evaluateRepo(repoUrl, slotKey = '', { runArena = true, preAuditOnly = false } = {}) {
  if (!repoUrl) return;
  return runBusy('', '', async () => {
    const { ok, data } = await riApi('/api/resources/scout/evaluate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        repo_url: repoUrl,
        slot_key: slotKey || '',
        run_arena: runArena,
        pre_audit_only: preAuditOnly,
      }),
    });
    if (!ok) {
      showToast('Audit lỗi: ' + (data.error || 'Unknown'), 'var(--red)');
      return;
    }
    const verdict = (data.arena && data.arena.verdict) || (data.candidate && data.candidate.track) || 'done';
    showToast(`Đã đánh giá ${data.candidate?.repo_full_name || repoUrl}: ${verdict}`);
  });
}

export async function distillBlueprint(repoUrl, customTakeaway = '') {
  if (!repoUrl) return;
  return runBusy('', '', async () => {
    const { ok, data } = await riApi('/api/resources/blueprint/distill', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        repo_url: repoUrl,
        custom_takeaway: customTakeaway || '',
        save_to_registry: true,
        save_to_kb: true,
      }),
    });
    if (ok && data.blueprint) {
      showToast(`Đã trích xuất Blueprint ${data.blueprint.repo_full_name} (lưu KB)`);
    } else {
      showToast('Trích xuất Blueprint lỗi: ' + (data.error || 'Unknown'), 'var(--red)');
    }
  });
}

export async function pruneEntropy() {
  return runBusy('', '', async () => {
    const { ok, data } = await riApi('/api/resources/scout/prune', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    });
    if (ok) {
      showToast(`Anti-Entropy xong · Dọn ${data.sandbox_clones_swept || 0} clone tạm`);
    } else {
      showToast('Prune lỗi: ' + (data.error || 'Unknown'), 'var(--red)');
    }
  });
}

export function getSlotForResource(res) {
  if (!res) return null;
  const slots = (state.intel && state.intel.slot_matrix) || [];
  const url = String(res.url || '').replace(/\/+$/, '').toLowerCase();
  const idLower = String(res.id || '').toLowerCase();
  for (const s of slots) {
    const p = s.active_champion || s.preferred;
    if (!p) continue;
    const pUrl = String(p.repo_url || '').replace(/\/+$/, '').toLowerCase();
    const pId = String(p.resource_id || '').toLowerCase();
    if ((pUrl && url && pUrl === url) || pId === idLower || pId.endsWith('/' + idLower)) {
      return s.slot_key;
    }
  }
  return null;
}

export async function runDriftCheck({ enrich = true, btnId = '' } = {}) {
  return runBusy(btnId, btnId ? 'Đang quét...' : '', async () => {
    const { ok, data } = await riApi('/api/resources/drift/check', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ rescan: true, enrich: Boolean(enrich) }),
    });
    if (ok) {
      const cnt = (data.drift_alerts || []).length;
      showToast(`Kiểm tra Drift xong: ${cnt} cảnh báo`);
    } else {
      showToast('Drift Check lỗi: ' + (data.error || 'Unknown'), 'var(--red)');
    }
  });
}

export async function openDriftFixModal({ resourceId = '', kind = '', targetProject = '' } = {}) {
  const modal = document.getElementById('drift-remediate-modal');
  if (!modal || !resourceId) return;

  const alerts = (state.intel && state.intel.drift_alerts) || (window.resData && window.resData.meta && window.resData.meta.drift_alerts) || [];
  let alert = alerts.find((a) => a.id === resourceId && (!kind || a.kind === kind)) || alerts.find((a) => a.id === resourceId) || null;

  let res = ((window.resData && window.resData.resources) || []).find((r) => r.id === resourceId) || null;
  if (!res) {
    try {
      const r = await riApi('/api/resources?id=' + encodeURIComponent(resourceId), { timeoutMs: 20000 });
      res = (r.data && (r.data.resource || (Array.isArray(r.data.resources) && r.data.resources[0]))) || null;
    } catch (_) {}
  }

  const amData = (res && res.auto_metrics && res.auto_metrics.data) || {};
  const effKind = kind || (alert && alert.kind) || 'version_drift';
  const resName = (alert && alert.name) || (res && res.name) || resourceId;
  const latestVer = (alert && alert.latest_version) || amData.npm_latest_version || amData.pypi_latest_version || amData.latest_release_tag || 'latest';
  const advisories = (alert && Array.isArray(alert.advisories) && alert.advisories.length)
    ? alert.advisories
    : (Array.isArray(amData.applicable_advisories) ? amData.applicable_advisories : []);
  const affProjs = (alert && Array.isArray(alert.affected_projects) && alert.affected_projects.length)
    ? alert.affected_projects
    : (Array.isArray(amData.project_drifts) ? amData.project_drifts : []);

  state.driftCtx = { resourceId, kind: effKind, name: resName };

  let projList = Array.isArray(window.projects) && window.projects.length ? window.projects : [];
  if (!projList.length) {
    try {
      const r = await riApi('/api/projects', { timeoutMs: 20000 });
      if (Array.isArray(r.data)) projList = r.data;
    } catch (_) {}
  }

  const kindLabel = effKind === 'security_advisory'
    ? 'Vá Security Advisory / CVE'
    : effKind === 'archived'
      ? 'Thay thế Repo Archived'
      : effKind === 'license_changed'
        ? 'Kiểm tra đổi License'
        : 'Nâng cấp Version Drift';

  const titleEl = document.getElementById('dr-title');
  if (titleEl) titleEl.textContent = `${kindLabel}: ${resName}`;
  const sumEl = document.getElementById('dr-summary');
  if (sumEl) {
    sumEl.innerHTML = `
      <div>${esc((alert && alert.message) || `Nâng cấp ${resName} lên bản mới nhất (${latestVer}) an toàn và verify test/build.`)}</div>
      <div class="mono" style="margin-top:4px;font-size:11px">Target version: <strong>${esc(latestVer)}</strong> · Affected projects: <strong>${affProjs.length}</strong></div>
    `;
  }

  const advEl = document.getElementById('dr-advisories');
  if (advEl) {
    if (advisories.length) {
      advEl.style.display = 'block';
      advEl.innerHTML = `
        <div style="font-weight:700;color:var(--red);margin-bottom:4px">Advisories ảnh hưởng (${advisories.length}):</div>
        ${advisories.slice(0, 4).map((a) => {
          const aid = a.cve_id || a.ghsa_id || 'GHSA';
          return `<div style="margin-top:3px">
            <strong>[${esc(String(a.severity || '').toUpperCase())}]</strong>
            ${a.html_url ? `<a href="${esc(safeUrl(a.html_url))}" target="_blank" rel="noopener noreferrer">${esc(aid)} ↗</a>` : esc(aid)}
            <span class="mono" style="color:var(--muted)">(${esc(a.vulnerable_version_range || '—')}${a.first_patched_version ? ' → fix: ' + esc(a.first_patched_version) : ''})</span>
          </div>`;
        }).join('')}
      `;
    } else {
      advEl.style.display = 'none';
      advEl.innerHTML = '';
    }
  }

  const sel = document.getElementById('dr-project');
  if (sel) {
    const affNames = new Set(affProjs.map((p) => p.project));
    const opts = [];
    if (affProjs.length) {
      opts.push('<optgroup label="Dự án đang bị drift / ảnh hưởng">');
      affProjs.forEach((p) => {
        const targetHint = (latestVer && latestVer !== 'latest') ? latestVer : (p.patched || p.latest || 'latest');
        const patchNote = (p.patched && p.patched !== targetHint) ? ` · vá từ ${p.patched}` : '';
        opts.push(`<option value="${esc(p.project)}">${esc(p.project)} (${esc(p.version || '?')} → ${esc(targetHint)}${esc(patchNote)})</option>`);
      });
      opts.push('</optgroup>');
    }
    opts.push('<optgroup label="Dự án khác trong SoftwareFactory">');
    projList
      .filter((p) => p.status !== 'archived' && !affNames.has(p.name))
      .sort((a, b) => a.name.localeCompare(b.name))
      .forEach((p) => {
        opts.push(`<option value="${esc(p.name)}">${esc(p.name)} [${esc(p.status)}]</option>`);
      });
    if (!affNames.has('factory')) {
      opts.push('<option value="factory">factory (SoftwareFactory Control Plane)</option>');
    }
    opts.push('</optgroup>');
    sel.innerHTML = opts.join('');
    if (targetProject && [...sel.options].some((o) => o.value === targetProject)) {
      sel.value = targetProject;
    } else if (affProjs.length) {
      sel.value = affProjs[0].project;
    }
  }

  const goalEl = document.getElementById('dr-goal');
  if (goalEl) goalEl.value = '';
  const resEl = document.getElementById('dr-result');
  if (resEl) {
    resEl.style.display = 'none';
    resEl.innerHTML = '';
  }

  modal.classList.add('show');
}

export function hideDriftFixModal({ force = false } = {}) {
  if (state.driftSubmitting && !force) return;
  document.getElementById('drift-remediate-modal')?.classList.remove('show');
}

export async function submitDriftRemediation(action = 'open_agent_chat') {
  const ctx = state.driftCtx;
  if (!ctx || state.driftSubmitting) return;
  const targetProject = document.getElementById('dr-project')?.value || '';
  const customGoal = document.getElementById('dr-goal')?.value?.trim() || '';
  if (!targetProject) {
    showToast('Chọn dự án cần xử lý trước nhé', 'var(--yellow)');
    return;
  }

  const openBtn = document.getElementById('dr-open-chat-btn');
  const saveBtn = document.getElementById('dr-save-pb-btn');
  const origOpen = openBtn ? openBtn.textContent : '';
  const origSave = saveBtn ? saveBtn.textContent : '';
  state.driftSubmitting = true;
  if (openBtn) openBtn.disabled = true;
  if (saveBtn) saveBtn.disabled = true;
  if (action === 'open_agent_chat' && openBtn) {
    openBtn.textContent = 'Đang tạo & mở Planning Chat...';
  } else if (action !== 'open_agent_chat' && saveBtn) {
    saveBtn.textContent = 'Đang lưu Playbook...';
  }

  const resEl = document.getElementById('dr-result');
  const bindCopyBtn = (promptText) => {
    resEl?.querySelector('#dr-copy-prompt-btn')?.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(promptText || '');
        showToast('Đã copy prompt xử lý drift vào clipboard');
      } catch (_) {
        showToast('Không thể copy tự động — xem trong Playbook', 'var(--yellow)');
      }
    });
  };

  try {
    const { ok, data } = await riApi('/api/resources/drift/remediate', {
      method: 'POST',
      timeoutMs: 30000,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        resource_id: ctx.resourceId,
        kind: ctx.kind,
        target_project: targetProject,
        action,
        custom_goal: customGoal,
      }),
    });
    if (!ok) {
      const errMsg = data?.error || 'Unknown';
      showToast('Tạo Fix Playbook lỗi: ' + errMsg, 'var(--red)');
      if (resEl) {
        resEl.style.display = 'block';
        resEl.style.borderLeftColor = 'var(--red)';
        resEl.innerHTML = `<div style="color:var(--red);font-weight:600">Không tạo được Playbook: ${esc(errMsg)}</div>`;
      }
      return;
    }

    if (typeof window.loadResources === 'function') {
      Promise.resolve(window.loadResources()).catch(() => {});
    }

    if (action === 'open_agent_chat') {
      if (data.conversation_id) {
        showToast(
          data.reused_conversation
            ? `Đang mở lại Planning Chat chưa chạy cho ${targetProject}`
            : `Đã tạo Playbook & mở Planning Chat cho ${targetProject}`
        );
        hideDriftFixModal({ force: true });
        if (typeof window.navigateTo === 'function') {
          window.navigateTo('dashboard', {
            convId: data.conversation_id,
            draftPrompt: data.remediation_prompt || '',
          });
        } else if (data.conversation_url) {
          window.location.href = data.conversation_url;
        }
        return;
      }
      showToast('Đã lưu Playbook nhưng không mở được Planning Chat (không tìm thấy dự án trong Control Plane)', 'var(--yellow)');
      if (resEl) {
        resEl.style.display = 'block';
        resEl.style.borderLeftColor = 'var(--yellow)';
        resEl.innerHTML = `
          <div style="font-weight:700;color:var(--yellow);margin-bottom:6px">Đã lưu Playbook, nhưng chưa tạo được Planning Chat</div>
          <div style="margin-bottom:4px">Không tìm thấy dự án <code>${esc(targetProject)}</code> (hoặc <code>factory</code>) trong Control Plane.</div>
          <div style="margin-bottom:6px">Playbook: <code>${esc(data.playbook_path)}</code></div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:8px">
            <button type="button" class="btn btn-sm" id="dr-copy-prompt-btn">Copy Prompt</button>
          </div>
        `;
        bindCopyBtn(data.remediation_prompt);
      }
      return;
    }

    showToast(`Đã tạo Upgrade Playbook cho ${targetProject}`);
    if (resEl) {
      resEl.style.display = 'block';
      resEl.style.borderLeftColor = 'var(--green)';
      resEl.innerHTML = `
        <div style="font-weight:700;color:var(--green);margin-bottom:6px">Đã tạo Drift Remediation Playbook</div>
        <div style="margin-bottom:4px"><strong>${esc(data.resource_name)}</strong>: <code class="mono">${esc(data.current_version || '?')} → ${esc(data.target_version || 'latest')}</code></div>
        <div style="margin-bottom:6px">Playbook: <code>${esc(data.playbook_path)}</code></div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:8px">
          <button type="button" class="btn btn-sm" id="dr-copy-prompt-btn">Copy Prompt</button>
        </div>
      `;
      bindCopyBtn(data.remediation_prompt);
    }
  } catch (err) {
    const errMsg = (err && err.message) ? err.message : 'Lỗi kết nối';
    showToast('Tạo Fix Playbook lỗi: ' + errMsg, 'var(--red)');
    if (resEl) {
      resEl.style.display = 'block';
      resEl.style.borderLeftColor = 'var(--red)';
      resEl.innerHTML = `<div style="color:var(--red);font-weight:600">Lỗi gọi server: ${esc(errMsg)}</div>`;
    }
  } finally {
    state.driftSubmitting = false;
    if (openBtn) {
      openBtn.disabled = false;
      openBtn.textContent = origOpen;
    }
    if (saveBtn) {
      saveBtn.disabled = false;
      saveBtn.textContent = origSave;
    }
  }
}

window.sfResourceIntel = {
  updateComponentDetail,
  refresh,
  switchTab,
  ingestRepo,
  ingestBatchRepos,
  searchByGoal,
  syncProjectLabs,
  loadLabs,
  loadFilteredReviews,
  renderHealthBanner,
  syncStarred,
  runDailyScout,
  refreshKnowledgeRadar,
  runDriftCheck,
  evaluateRepo,
  distillBlueprint,
  pruneEntropy,
  openDriftFixModal,
  hideDriftFixModal,
  submitDriftRemediation,
  getSlotForResource,
};

document.addEventListener('DOMContentLoaded', () => {
  setInterval(() => {
    if (!document.hidden && !state.busy && document.getElementById('page-resources')?.getClientRects().length) refresh();
  }, 60000);
  const intakeForm = document.getElementById('ri-intake-form');
  intakeForm?.addEventListener('submit', (ev) => {
    ev.preventDefault();
    const val = document.getElementById('ri-intake-input')?.value || '';
    const proj = document.getElementById('ri-intake-project')?.value || '';
    ingestRepo(val, '', proj);
  });

  const batchDrawer = document.getElementById('ri-batch-drawer');
  const goalDrawer = document.getElementById('ri-goal-drawer');
  document.getElementById('ri-batch-toggle-btn')?.addEventListener('click', () => {
    if (!batchDrawer) return;
    const showBatch = batchDrawer.style.display === 'none';
    batchDrawer.style.display = showBatch ? 'block' : 'none';
    if (showBatch && goalDrawer) goalDrawer.style.display = 'none';
  });
  document.getElementById('ri-batch-close-btn')?.addEventListener('click', () => {
    if (batchDrawer) batchDrawer.style.display = 'none';
  });
  document.getElementById('ri-batch-submit-btn')?.addEventListener('click', () => {
    const raw = document.getElementById('ri-batch-input')?.value || '';
    const note = document.getElementById('ri-batch-note')?.value || '';
    const proj = document.getElementById('ri-intake-project')?.value || '';
    ingestBatchRepos(raw, { projectSlug: proj, note });
  });
  document.getElementById('ri-goal-toggle-btn')?.addEventListener('click', () => {
    if (!goalDrawer) return;
    const showGoal = goalDrawer.style.display === 'none';
    goalDrawer.style.display = showGoal ? 'block' : 'none';
    if (showGoal && batchDrawer) batchDrawer.style.display = 'none';
  });
  document.getElementById('ri-goal-close-btn')?.addEventListener('click', () => {
    if (goalDrawer) goalDrawer.style.display = 'none';
  });
  document.getElementById('ri-goal-form')?.addEventListener('submit', (ev) => {
    ev.preventDefault();
    const q = document.getElementById('ri-goal-input')?.value || '';
    const proj = document.getElementById('ri-intake-project')?.value || '';
    searchByGoal(q, { projectSlug: proj });
  });

  document.getElementById('sync-stars-btn')?.addEventListener('click', () => syncStarred());
  document.getElementById('daily-scout-btn')?.addEventListener('click', () => runDailyScout({ dryRun: false }));
  document.getElementById('ri-menu-radar-btn')?.addEventListener('click', () => refreshKnowledgeRadar());
  document.getElementById('dr-cancel-btn')?.addEventListener('click', () => hideDriftFixModal());
  document.getElementById('dr-save-pb-btn')?.addEventListener('click', () => submitDriftRemediation('save_playbook'));
  document.getElementById('dr-open-chat-btn')?.addEventListener('click', () => submitDriftRemediation('open_agent_chat'));
  const driftModal = document.getElementById('drift-remediate-modal');
  driftModal?.addEventListener('click', (ev) => {
    if (ev.target === driftModal) hideDriftFixModal();
  });
  document.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape' && document.getElementById('drift-remediate-modal')?.classList.contains('show')) {
      hideDriftFixModal();
    }
  });

  // Close overflow menus when clicking outside or selecting an action
  document.addEventListener('click', (ev) => {
    const inside = ev.target.closest?.('details.ri-overflow-menu');
    document.querySelectorAll('details.ri-overflow-menu[open]').forEach((menu) => {
      if (menu !== inside || ev.target.closest?.('.ri-overflow-item')) {
        menu.removeAttribute('open');
      }
    });
  });

  // Keyboard accessibility for clickable Resource rows
  document.addEventListener('keydown', (ev) => {
    if (ev.key !== 'Enter' && ev.key !== ' ') return;
    const row = ev.target.closest?.('tr.ri-row-clickable[data-res-id]');
    if (!row) return;
    ev.preventDefault();
    if (typeof window.showResDetail === 'function') {
      window.showResDetail(row.dataset.resId);
    }
  });
});
