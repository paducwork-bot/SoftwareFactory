/**
 * SoftwareFactory — Unified Resource Intelligence Module
 * ======================================================
 * Connects the `/resources` page to the full GitHub Scout, Capability Slot Matrix,
 * Goal-to-GitHub Finder, Personal Stars Sync, Track B Idea Watchlist, Drift/CVE Alerts,
 * and the AI Agent Tooling Brief preview.
 */

const state = {
  activeTab: 'registry', // registry | blueprints | slots | discovery | watchlist
  intel: null,
  goalResult: null,
  applyCtx: null,
  busy: false,
  lastActionMsg: '',
  lastActionTone: 'muted',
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

function showToast(msg, color) {
  if (typeof window.toast === 'function') {
    window.toast(msg, color);
  }
}

async function riApi(url, opts = {}) {
  const headers = {
    'X-SF-Requested-With': 'SoftwareFactory',
    ...(opts.headers || {}),
  };
  const resp = await fetch(url, { ...opts, headers });
  const data = await resp.json().catch(() => ({ ok: false, error: `HTTP ${resp.status}` }));
  if (resp.status === 401) {
    window.location.href = '/login';
    throw new Error('Unauthorized');
  }
  return { ok: resp.ok && data.ok !== false, status: resp.status, data };
}

function pill(text, color = 'var(--muted)') {
  return `<span class="mono" style="display:inline-flex;align-items:center;padding:2px 7px;border-radius:999px;font-size:10.5px;font-weight:600;border:1px solid color-mix(in srgb, ${color} 40%, var(--border));color:${color};background:color-mix(in srgb, ${color} 11%, transparent)">${esc(text)}</span>`;
}

function statusPill(status) {
  const s = String(status || 'unknown');
  if (s === 'promoted' || s === 'completed') return pill(s, 'var(--green)');
  if (s === 'trial_passed' || s === 'discovered') return pill(s, 'var(--accent)');
  if (s === 'safety_failed' || s === 'failed') return pill(s, 'var(--red)');
  if (s === 'lost_arena' || s === 'rejected' || s === 'stale') return pill(s, 'var(--yellow)');
  return pill(s, 'var(--muted)');
}

function tierPill(tier) {
  const t = String(tier || '');
  if (!t) return '';
  if (t === 'slot_benchmark') return pill('🏆 slot_benchmark', 'var(--green)');
  if (t === 'unit_tests') return pill('🧪 unit_tests', 'var(--cyan)');
  if (t === 'cli_exec') return pill('⚡ cli_exec', 'var(--accent)');
  if (t === 'skill_verified') return pill('🤖 skill_verified', 'var(--cyan)');
  if (t === 'syntax_only') return pill('⚠ syntax_only (needs benchmark)', 'var(--yellow)');
  return pill(t, 'var(--red)');
}

function axisBadge(axis) {
  const a = String(axis || 'time');
  const map = { space: ['SPACE', 'var(--cyan)'], time: ['TIME', 'var(--accent)'], energy: ['ENERGY', 'var(--green)'] };
  const [lbl, col] = map[a] || [a.toUpperCase(), 'var(--muted)'];
  return pill(lbl, col);
}

function renderTabsBar() {
  const host = document.getElementById('res-intel-tabs');
  if (!host) return;
  const d = state.intel || {};
  const slots = Array.isArray(d.slot_matrix) ? d.slot_matrix : [];
  const bps = Array.isArray(d.blueprints) ? d.blueprints : [];
  const cands = Array.isArray(d.direct_code_candidates) ? d.direct_code_candidates : [];
  const wl = Array.isArray(d.watchlist) ? d.watchlist : [];
  const pendingReview = cands.filter((c) => c.status === 'trial_passed' || c.status === 'discovered').length;
  const regMeta = (window.resData && window.resData.meta) || {};
  const regHighLev = regMeta.high_leverage_count != null ? regMeta.high_leverage_count : (regMeta.total || 0);

  const tabs = [
    { id: 'registry', label: `💎 High-Leverage (${regHighLev})` },
    { id: 'blueprints', label: `🏛️ Blueprints (${bps.length})` },
    { id: 'slots', label: `⚔️ Capability Slots (${slots.length})` },
    { id: 'discovery', label: `🔎 Feature & Goal Finder${pendingReview ? ` (${pendingReview})` : ''}` },
    { id: 'watchlist', label: `📝 Watchlist & Agent Brief (${wl.length})` },
  ];

  host.innerHTML = `
    <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin:12px 0 14px;padding-bottom:10px;border-bottom:1px solid var(--border)">
      <div style="display:flex;gap:6px;flex-wrap:wrap">
        ${tabs.map((t) => `
          <button type="button" class="btn btn-sm ${state.activeTab === t.id ? 'btn-primary' : ''}" data-ri-tab="${t.id}">
            ${esc(t.label)}
          </button>
        `).join('')}
      </div>
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:11.5px;color:var(--muted)">
        ${d.cache_stats ? `
          <span title="WD_BLACK ETag Cache">
            ${d.cache_stats.github_token_active ? '🔑 GitHub Token OK' : '⚠ No GH Token'}
            ${d.cache_stats.rate_limit_remaining != null ? ` · Quota ${d.cache_stats.rate_limit_remaining}` : ''}
            ${(d.cache_stats.cache_hits || d.cache_stats.not_modified_304) ? ` · Cache/304: ${(d.cache_stats.cache_hits || 0) + (d.cache_stats.not_modified_304 || 0)}` : ''}
          </span>
        ` : ''}
      </div>
    </div>
  `;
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
  host.style.display = 'flex';
  host.innerHTML = `
    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
      <strong style="color:var(--yellow)">⚠️ GitHub Drift &amp; Security Alerts (${alerts.length}):</strong>
      ${alerts.slice(0, 5).map((a) => {
        const col = a.severity === 'critical' || a.severity === 'high' ? 'var(--red)' : 'var(--yellow)';
        return `<button type="button" class="btn btn-xs" style="border-color:${col};color:${col}" data-ri-open-res="${esc(a.id)}">${esc(a.name)}: ${esc(a.message)}</button>`;
      }).join('')}
    </div>
  `;
  host.querySelectorAll('[data-ri-open-res]').forEach((btn) => {
    btn.addEventListener('click', () => {
      switchTab('registry');
      if (typeof window.showResDetail === 'function') window.showResDetail(btn.dataset.riOpenRes);
    });
  });
}

function renderBlueprintsTab() {
  const host = document.getElementById('res-tab-blueprints');
  if (!host) return;
  const d = state.intel || {};
  const bps = Array.isArray(d.blueprints) ? d.blueprints : [];

  const modeBadge = (m) => {
    if (m === 'drop_in_tool') return pill('🔧 drop_in_tool', 'var(--green)');
    if (m === 'hybrid_fork_or_learn') return pill('⚡ hybrid_fork_or_learn', 'var(--cyan)');
    return pill('🏛️ extract_pattern_blueprint', 'var(--accent)');
  };

  host.innerHTML = `
    <div class="card" style="margin-bottom:14px">
      <h3 style="margin-top:0">🏛️ Trích xuất Architectural Blueprint từ GitHub (0-Disk · Kiểu học cấu trúc Paperclip)</h3>
      <div style="font-size:12px;color:var(--muted);margin-bottom:10px">
        Dán bất kỳ repo GitHub nào có kiến trúc / tính năng xuất sắc (VD: <code>paperclipai/paperclip</code>, <code>garrytan/gstack</code>, <code>fishjar/kiss-translator</code>). Hệ thống đọc Git Tree + README qua API (0 byte disk), rút ra <strong>tầng kiến trúc</strong>, <strong>pattern học được</strong>, <strong>hook cho tính năng tương lai</strong>, lưu thành thẻ Markdown vào Knowledge Base và tự bơm vào AI Agent khi bạn build tính năng liên quan!
      </div>
      <div style="display:grid;grid-template-columns:1.2fr 1.4fr auto;gap:8px;align-items:center">
        <input id="ri-bp-repo" class="input-dark" placeholder="https://github.com/owner/repo hoặc owner/repo" />
        <input id="ri-bp-note" class="input-dark" placeholder="Ý tưởng hay muốn ghi nhớ (optional — VD: học cấu trúc control plane + budget cap)" />
        <button type="button" class="btn btn-primary" id="ri-bp-distill-btn" ${state.busy ? 'disabled' : ''}>🏛️ Distill Blueprint</button>
      </div>
    </div>

    <div class="grid grid-2">
      ${bps.map((bp) => `
        <div class="card">
          <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;margin-bottom:6px">
            <div>
              <a href="${esc(safeUrl(bp.repo_url))}" target="_blank" rel="noopener noreferrer" style="font-size:15px;font-weight:700">${esc(bp.repo_full_name)}</a>
              <div style="font-size:11.5px;color:var(--muted);margin-top:2px">⭐ ${fmtNum(bp.stars)} · ${esc(bp.language || 'Multi')} · License: ${esc(bp.license || '—')}</div>
            </div>
            <div>${modeBadge(bp.reuse_mode)}</div>
          </div>
          <div style="font-size:12.5px;line-height:1.45;margin-bottom:8px">${esc(bp.summary)}</div>
          ${(bp.architecture_layers || []).length ? `
            <div style="display:flex;gap:4px;flex-wrap:wrap;margin-bottom:8px">
              ${bp.architecture_layers.map((l) => pill(l, 'var(--cyan)')).join('')}
            </div>
          ` : ''}
          <div style="font-size:12px;margin-bottom:8px">
            <strong>💡 Học &amp; áp dụng lại được gì:</strong>
            <ul style="margin:4px 0 0 18px;line-height:1.45">
              ${(bp.borrowable_patterns || []).slice(0, 4).map((p) => `<li>${esc(p)}</li>`).join('')}
            </ul>
          </div>
          ${(bp.future_feature_hooks || []).length ? `
            <div style="font-size:11.5px;margin-bottom:6px">
              <strong style="color:var(--muted)">🎯 Tính năng tương lai:</strong>
              ${bp.future_feature_hooks.slice(0, 8).map((h) => `<span class="tag">${esc(h)}</span>`).join(' ')}
            </div>
          ` : ''}
          ${(bp.avoid_copying || []).length ? `
            <div style="font-size:11px;color:var(--yellow);margin-bottom:6px">⚠ ${esc(bp.avoid_copying[0])}</div>
          ` : ''}
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-top:8px;padding-top:8px;border-top:1px solid var(--border);font-size:11px;color:var(--muted)">
            <span>📄 <code>${esc(bp.kb_doc_path || '—')}</code></span>
            <div style="display:flex;gap:4px">
              <button type="button" class="btn btn-xs btn-primary" data-ri-bp-apply="${esc(bp.repo_url)}" data-ri-bp-name="${esc(bp.repo_full_name)}" ${state.busy ? 'disabled' : ''}>🚀 Apply vào Dự án</button>
              <button type="button" class="btn btn-xs" data-ri-bp-refresh="${esc(bp.repo_full_name)}" ${state.busy ? 'disabled' : ''}>🔄 Re-Distill</button>
            </div>
          </div>
        </div>
      `).join('') || `
        <div class="card" style="grid-column:1/-1;text-align:center;color:var(--muted);padding:28px">
          Chưa có Architectural Blueprint nào được trích xuất. Hãy dán 1 repo bạn ấn tượng (VD: <code>paperclipai/paperclip</code> hoặc <code>garrytan/gstack</code>) ở khung trên để rút gọn ngay thành Blueprint tái sử dụng!
        </div>
      `}
    </div>
  `;

  const submit = () => {
    const repo = host.querySelector('#ri-bp-repo')?.value?.trim() || '';
    const note = host.querySelector('#ri-bp-note')?.value?.trim() || '';
    distillBlueprint(repo, note);
  };
  host.querySelector('#ri-bp-distill-btn')?.addEventListener('click', submit);
  host.querySelector('#ri-bp-repo')?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') submit();
  });
  host.querySelectorAll('[data-ri-bp-apply]').forEach((btn) => {
    btn.addEventListener('click', () => openApplyModal({
      repoUrl: btn.dataset.riBpApply,
      name: btn.dataset.riBpName,
      defaultMode: 'adopt_pattern',
    }));
  });
  host.querySelectorAll('[data-ri-bp-refresh]').forEach((btn) => {
    btn.addEventListener('click', () => distillBlueprint(btn.dataset.riBpRefresh, ''));
  });
}

function renderSlotsTab() {
  const host = document.getElementById('res-tab-slots');
  if (!host) return;
  const d = state.intel || {};
  const slots = Array.isArray(d.slot_matrix) ? d.slot_matrix : [];

  host.innerHTML = `
    <div class="card" style="margin-bottom:14px">
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:12px">
        <div>
          <h3 style="margin:0">⚔️ Capability Slot Matrix (Anti-Entropy: Tối đa 1 Primary + 1 Fallback / Slot)</h3>
          <div style="font-size:12px;color:var(--muted);margin-top:3px">Mọi công cụ chỉ là Champion tạm thời — bất kỳ repo GitHub nào an toàn hơn, nhanh hơn, gọn hơn và pass kiểm thử thật đều có thể thay thế.</div>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          <button type="button" class="btn btn-sm" id="ri-slots-prune-btn" ${state.busy ? 'disabled' : ''}>🧹 Prune Anti-Entropy</button>
          <button type="button" class="btn btn-sm btn-primary" id="ri-slots-scout-btn" ${state.busy ? 'disabled' : ''}>🚀 Chạy Scout + Arena</button>
        </div>
      </div>

      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Capability Slot</th>
              <th>👑 Active Champion (Primary)</th>
              <th style="text-align:center">Arena Score</th>
              <th>Install / Wrapper</th>
              <th>Fallback &amp; Retired</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            ${slots.map((s) => {
              const p = s.primary || {};
              const fb = (s.fallbacks || [])[0];
              const ev = p.evidence || {};
              const hasPath = Boolean(p.install_path);
              const canInstall = Boolean(p.repo_url) && !hasPath;
              return `
                <tr>
                  <td>
                    <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                      ${axisBadge(s.axis_focus)}
                      <strong class="mono">${esc(s.slot_key)}</strong>
                    </div>
                    <div style="font-size:11.5px;color:var(--muted);margin-top:3px">${esc(s.display_name || s.description)}</div>
                  </td>
                  <td>
                    ${p.repo_url
                      ? `<a href="${esc(safeUrl(p.repo_url))}" target="_blank" rel="noopener noreferrer" style="font-weight:700">${esc(p.display_name || p.resource_id)}</a>`
                      : `<strong>${esc(p.display_name || p.resource_id || 'empty')}</strong>`}
                    <div class="mono" style="font-size:11px;color:var(--muted);margin-top:3px">
                      ${p.execution_ms != null ? `${p.execution_ms}ms` : '—'} · ${Number(p.footprint_kb || 0).toFixed(0)}KB · deps: ${p.dependency_count ?? 0}
                      ${ev.verification_tier ? ' · ' + tierPill(ev.verification_tier) : ''}
                    </div>
                  </td>
                  <td style="text-align:center">
                    <span style="font-size:16px;font-weight:700;color:var(--green)">${Number(p.arena_score || 0).toFixed(1)}</span>
                    <div style="font-size:10px;color:var(--muted)">/100</div>
                  </td>
                  <td style="font-size:11.5px">
                    ${hasPath
                      ? `<code style="background:var(--bg);padding:2px 6px;border-radius:4px">${esc(p.install_path)}</code>`
                      : (p.repo_url
                        ? `<span style="color:var(--yellow)">⏳ Chưa cài wrapper trên WD_BLACK</span>`
                        : '<span style="color:var(--muted)">Builtin</span>')}
                  </td>
                  <td style="font-size:11.5px">
                    ${fb ? `<div>FB: <strong>${esc(fb.resource_id)}</strong> (${Number(fb.arena_score || 0).toFixed(1)})</div>` : '<span style="color:var(--muted)">No fallback</span>'}
                    ${s.retired_count ? `<div style="color:var(--muted);font-size:10.5px;margin-top:2px">Retired: ${s.retired_count}</div>` : ''}
                  </td>
                  <td style="white-space:nowrap">
                    ${canInstall ? `<button type="button" class="btn btn-xs btn-primary" data-ri-install-slot="${esc(s.slot_key)}" data-ri-install-res="${esc(p.resource_id)}" ${state.busy ? 'disabled' : ''}>📦 Install Wrapper</button>` : ''}
                    <button type="button" class="btn btn-xs" data-ri-find-slot="${esc(s.slot_key)}">🔎 Tìm đối thủ</button>
                  </td>
                </tr>
              `;
            }).join('') || '<tr><td colspan="6" style="text-align:center;color:var(--muted);padding:20px">Chưa có Capability Slot nào.</td></tr>'}
          </tbody>
        </table>
      </div>
    </div>
  `;

  host.querySelector('#ri-slots-prune-btn')?.addEventListener('click', () => pruneEntropy());
  host.querySelector('#ri-slots-scout-btn')?.addEventListener('click', () => runDailyScout({ dryRun: false }));
  host.querySelectorAll('[data-ri-install-slot]').forEach((btn) => {
    btn.addEventListener('click', () => installWrapper(btn.dataset.riInstallSlot, btn.dataset.riInstallRes));
  });
  host.querySelectorAll('[data-ri-find-slot]').forEach((btn) => {
    btn.addEventListener('click', () => {
      switchTab('discovery');
      const inp = document.getElementById('ri-goal-input');
      if (inp) {
        inp.value = btn.dataset.riFindSlot.replace(/-/g, ' ');
        inp.focus();
      }
    });
  });
}

function renderDiscoveryTab() {
  const host = document.getElementById('res-tab-discovery');
  if (!host) return;
  const d = state.intel || {};
  const slots = Array.isArray(d.slot_matrix) ? d.slot_matrix : [];
  const cands = Array.isArray(d.direct_code_candidates) ? d.direct_code_candidates : [];
  const runs = Array.isArray(d.recent_runs) ? d.recent_runs : [];
  const gr = state.goalResult;

  const slotOptions = slots
    .map((s) => `<option value="${esc(s.slot_key)}">${esc(s.slot_key)} — ${esc(s.display_name)}</option>`)
    .join('');

  host.innerHTML = `
    <div class="grid grid-2" style="margin-bottom:14px">
      <!-- Goal-to-GitHub Finder -->
      <div class="card">
        <h3 style="margin-top:0">🧭 Goal-to-GitHub Finder (Tìm theo mục tiêu dự án)</h3>
        <div style="font-size:12px;color:var(--muted);margin-bottom:10px">Nhập mục tiêu bằng tiếng Việt hoặc Anh — hệ thống tự kiểm tra Slot Champion sẵn có, Watchlist cũ và tìm repo GitHub mới nhất.</div>
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          <input id="ri-goal-input" class="input-dark" style="flex:1;min-width:200px" placeholder="VD: nén context AST cho agent / headless browser vượt cloudflare" value="${esc(gr?.goal || '')}" />
          <button type="button" class="btn btn-primary" id="ri-goal-search-btn" ${state.busy ? 'disabled' : ''}>🔎 Tìm trên GitHub</button>
        </div>
        ${gr ? `
          <div style="margin-top:12px;padding-top:10px;border-top:1px solid var(--border);font-size:12px">
            <div style="color:var(--muted);margin-bottom:6px">Query: <code>${esc(gr.normalized_query || '')}</code></div>
            ${(gr.blueprint_matches || []).length ? `
              <div style="margin-bottom:8px">
                <strong style="color:var(--cyan)">🏛️ Architectural Blueprints đã trích xuất (học &amp; áp dụng ngay):</strong>
                ${gr.blueprint_matches.map((b) => `
                  <div style="margin-top:4px;padding:6px 8px;border:1px solid var(--border);border-left:3px solid var(--cyan);border-radius:6px">
                    <a href="${esc(safeUrl(b.repo_url))}" target="_blank" rel="noopener noreferrer"><strong>${esc(b.repo_full_name)}</strong></a>
                    <span style="color:var(--muted)"> (⭐ ${fmtNum(b.stars)} · ${esc(b.reuse_mode)})</span>
                    <div style="margin-top:2px">${esc((b.borrowable_patterns || []).join(' · '))}</div>
                    ${b.kb_doc_path ? `<div style="font-size:11px;color:var(--muted);margin-top:2px">📄 <code>${esc(b.kb_doc_path)}</code></div>` : ''}
                  </div>
                `).join('')}
              </div>
            ` : ''}
            ${(gr.local_recommendations || []).length ? `
              <div style="margin-bottom:8px">
                <strong style="color:var(--green)">✅ Đã có sẵn trong SoftwareFactory:</strong>
                ${gr.local_recommendations.map((r) => `
                  <div style="margin-top:4px;padding:6px 8px;border:1px solid var(--border);border-radius:6px">
                    <strong>${esc(r.name)}</strong> ${r.slot_key ? pill(r.slot_key, 'var(--cyan)') : ''} · ${esc(r.reason)}
                  </div>
                `).join('')}
              </div>
            ` : ''}
            ${(gr.watchlist_matches || []).length ? `
              <div style="margin-bottom:8px">
                <strong style="color:var(--yellow)">📝 Khớp Track B Watchlist đã lưu:</strong>
                ${gr.watchlist_matches.map((w) => `
                  <div style="margin-top:4px;padding:6px 8px;border:1px solid var(--border);border-radius:6px">
                    <a href="${esc(safeUrl(w.repo_url))}" target="_blank" rel="noopener noreferrer"><strong>${esc(w.repo_full_name)}</strong></a> (⭐ ${fmtNum(w.stars)}) — ${esc(w.why_useful)}
                  </div>
                `).join('')}
              </div>
            ` : ''}
            ${(gr.github_candidates || []).length ? `
              <div>
                <strong>🌐 Kết quả GitHub mới (${gr.github_candidates.length}):</strong>
                ${gr.github_candidates.slice(0, 6).map((c) => `
                  <div style="margin-top:5px;padding:6px 8px;border:1px solid var(--border);border-radius:6px;display:flex;justify-content:space-between;align-items:center;gap:8px">
                    <div style="min-width:0">
                      <a href="${esc(safeUrl(c.repo_url))}" target="_blank" rel="noopener noreferrer"><strong>${esc(c.repo_full_name)}</strong></a>
                      <span style="color:var(--muted)"> · ⭐ ${fmtNum(c.stars)} · ${esc(c.language || '—')}</span>
                      ${c.slot_key ? ' ' + pill(c.slot_key, 'var(--cyan)') : ''}
                      <div style="color:var(--muted);font-size:11px;margin-top:2px">${esc((c.description || c.why_useful || '').slice(0, 110))}</div>
                    </div>
                    <div style="display:flex;gap:4px;flex-shrink:0">
                      <button type="button" class="btn btn-xs" data-ri-bp-repo="${esc(c.repo_full_name)}" ${state.busy ? 'disabled' : ''} title="Trích xuất Architectural Blueprint (0-Disk)">🏛️ Blueprint</button>
                      <button type="button" class="btn btn-xs btn-primary" data-ri-eval-repo="${esc(c.repo_full_name)}" data-ri-eval-slot="${esc(c.slot_key || (gr.matched_slots && gr.matched_slots[0]) || '')}" ${state.busy ? 'disabled' : ''}>⚔️ Arena</button>
                    </div>
                  </div>
                `).join('')}
              </div>
            ` : (gr.error ? `<div style="color:var(--red)">${esc(gr.error)}</div>` : '<div style="color:var(--muted)">Không tìm thấy repo GitHub mới phù hợp.</div>')}
          </div>
        ` : ''}
      </div>

      <!-- Direct Repo Auditor & Arena Evaluator -->
      <div class="card">
        <h3 style="margin-top:0">⚔️ Test &amp; So sánh Repo GitHub trực tiếp</h3>
        <div style="font-size:12px;color:var(--muted);margin-bottom:10px">Dán URL GitHub hoặc <code>owner/repo</code> để chạy Zero-Trust Safety Audit + Sandbox Arena đối đầu Champion hiện tại (clone xong tự xóa).</div>
        <div style="display:flex;flex-direction:column;gap:8px">
          <input id="ri-manual-repo" class="input-dark" placeholder="https://github.com/owner/repo hoặc owner/repo" />
          <select id="ri-manual-slot" class="input-dark">
            <option value="">Tự phân loại Capability Slot / Track B Watchlist</option>
            ${slotOptions}
          </select>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            <button type="button" class="btn btn-primary" id="ri-eval-arena-btn" ${state.busy ? 'disabled' : ''}>⚔️ Audit + Chạy Arena</button>
            <button type="button" class="btn" id="ri-eval-preaudit-btn" ${state.busy ? 'disabled' : ''}>🛡️ Pre-Audit (0-Disk)</button>
            <button type="button" class="btn" id="ri-scout-dry-btn" ${state.busy ? 'disabled' : ''}>🔎 Scout Dry-Run</button>
          </div>
        </div>
        ${runs.length ? `
          <div style="margin-top:12px;padding-top:10px;border-top:1px solid var(--border);font-size:11.5px;color:var(--muted)">
            <strong>Lần Scout gần nhất:</strong> ${statusPill(runs[0].status)} · ${esc(runs[0].trigger_source)} · ${esc(String(runs[0].started_at || '').slice(0, 16).replace('T', ' '))}
            · Tìm thấy <strong>${runs[0].candidates_found || 0}</strong> (Track A: ${runs[0].direct_code_count || 0}, Watchlist: ${runs[0].watchlist_count || 0}, Arena wins: ${runs[0].arena_wins || 0})
          </div>
        ` : ''}
      </div>
    </div>

    <!-- Track A Discovery Queue Table -->
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;flex-wrap:wrap;gap:8px">
        <h3 style="margin:0">🔎 Track A · Discovery Queue (${cands.length} challengers)</h3>
        <span style="font-size:11.5px;color:var(--muted)">Candidate có <code>syntax_only</code> sẽ dừng ở <code>trial_passed</code> để bạn duyệt benchmark thật — không tự lật đổ Champion.</span>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Repository</th>
              <th>Target Slot</th>
              <th>Status &amp; Safety</th>
              <th style="text-align:center">Arena / Tier</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            ${cands.map((c) => {
              const ar = c.arena_report || {};
              const sr = c.safety_report || {};
              const risk = sr.risk_level || '—';
              const riskCol = risk === 'low' ? 'var(--green)' : risk === 'critical' || risk === 'high' ? 'var(--red)' : 'var(--muted)';
              const score = ar.challenger_score != null ? Number(ar.challenger_score).toFixed(1) : '—';
              return `
                <tr>
                  <td>
                    <a href="${esc(safeUrl(c.repo_url))}" target="_blank" rel="noopener noreferrer"><strong>${esc(c.repo_full_name)}</strong></a>
                    <span style="margin-left:6px;font-size:11px;color:var(--muted)">⭐ ${fmtNum(c.stars)}${c.star_velocity > 0 ? ` (+${c.star_velocity})` : ''} · ${esc(c.language || '—')} · ${esc(c.license || '—')}</span>
                    <div style="font-size:11.5px;color:var(--muted);margin-top:2px">${esc((c.description || c.triage_reason || '').slice(0, 110))}</div>
                  </td>
                  <td>${c.slot_key ? pill(c.slot_key, 'var(--cyan)') : '<span style="color:var(--muted)">—</span>'}</td>
                  <td>
                    <div style="display:flex;gap:4px;flex-wrap:wrap;align-items:center">
                      ${statusPill(c.status)}
                      ${sr.risk_level ? pill('risk:' + risk, riskCol) : ''}
                    </div>
                  </td>
                  <td style="text-align:center">
                    <div style="font-weight:700">${score !== '—' ? score + '/100' : '—'}</div>
                    <div style="margin-top:2px">${tierPill(ar.verification_tier || (ar.smoke && ar.smoke.verification_tier))}</div>
                  </td>
                  <td style="white-space:nowrap">
                    <button type="button" class="btn btn-xs btn-primary" data-ri-apply-url="${esc(c.repo_url)}" data-ri-apply-name="${esc(c.repo_full_name)}" ${state.busy ? 'disabled' : ''} title="Mở cổng Apply vào dự án">🚀</button>
                    <button type="button" class="btn btn-xs" data-ri-bp-repo="${esc(c.repo_full_name)}" ${state.busy ? 'disabled' : ''} title="Trích xuất Blueprint học kiến trúc (0-Disk)">🏛️</button>
                    <button type="button" class="btn btn-xs" data-ri-eval-repo="${esc(c.repo_full_name)}" data-ri-eval-slot="${esc(c.slot_key || '')}" ${state.busy ? 'disabled' : ''}>⚔️ Arena</button>
                    ${c.status !== 'safety_failed' && c.status !== 'promoted' && c.slot_key ? `<button type="button" class="btn btn-xs btn-primary" data-ri-promote-repo="${esc(c.repo_full_name)}" data-ri-promote-slot="${esc(c.slot_key)}" ${state.busy ? 'disabled' : ''}>🏆 Promote</button>` : ''}
                    ${c.status !== 'rejected' ? `<button type="button" class="btn btn-xs" data-ri-reject-repo="${esc(c.repo_full_name)}" ${state.busy ? 'disabled' : ''}>🚫</button>` : ''}
                  </td>
                </tr>
              `;
            }).join('') || '<tr><td colspan="5" style="text-align:center;color:var(--muted);padding:24px">Chưa có candidate Track A nào. Bấm <strong>🚀 Daily Scout</strong> hoặc <strong>⭐ Sync Stars</strong> ở góc trên để quét GitHub!</td></tr>'}
          </tbody>
        </table>
      </div>
    </div>
  `;

  host.querySelector('#ri-goal-search-btn')?.addEventListener('click', () => {
    const val = host.querySelector('#ri-goal-input')?.value?.trim() || '';
    findByGoal(val);
  });
  host.querySelector('#ri-goal-input')?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') findByGoal(e.target.value.trim());
  });
  host.querySelector('#ri-eval-arena-btn')?.addEventListener('click', () => {
    const repo = host.querySelector('#ri-manual-repo')?.value?.trim() || '';
    const slot = host.querySelector('#ri-manual-slot')?.value || '';
    evaluateRepo(repo, slot, { runArena: true });
  });
  host.querySelector('#ri-eval-preaudit-btn')?.addEventListener('click', () => {
    const repo = host.querySelector('#ri-manual-repo')?.value?.trim() || '';
    evaluateRepo(repo, '', { preAuditOnly: true });
  });
  host.querySelector('#ri-scout-dry-btn')?.addEventListener('click', () => runDailyScout({ dryRun: true }));

  host.querySelectorAll('[data-ri-apply-url]').forEach((btn) => {
    btn.addEventListener('click', () => openApplyModal({
      repoUrl: btn.dataset.riApplyUrl,
      name: btn.dataset.riApplyName,
    }));
  });
  host.querySelectorAll('[data-ri-bp-repo]').forEach((btn) => {
    btn.addEventListener('click', () => distillBlueprint(btn.dataset.riBpRepo, ''));
  });
  host.querySelectorAll('[data-ri-eval-repo]').forEach((btn) => {
    btn.addEventListener('click', () => evaluateRepo(btn.dataset.riEvalRepo, btn.dataset.riEvalSlot, { runArena: true }));
  });
  host.querySelectorAll('[data-ri-promote-repo]').forEach((btn) => {
    btn.addEventListener('click', () => promoteCandidate(btn.dataset.riPromoteRepo, btn.dataset.riPromoteSlot));
  });
  host.querySelectorAll('[data-ri-reject-repo]').forEach((btn) => {
    btn.addEventListener('click', () => rejectCandidate(btn.dataset.riRejectRepo));
  });
}

function renderWatchlistTab() {
  const host = document.getElementById('res-tab-watchlist');
  if (!host) return;
  const d = state.intel || {};
  const wl = Array.isArray(d.watchlist) ? d.watchlist : [];
  const slots = Array.isArray(d.slot_matrix) ? d.slot_matrix : [];
  const brief = String(d.tooling_brief_preview || '');
  const briefTok = d.tooling_brief_tokens_est || 0;

  host.innerHTML = `
    <div class="grid grid-2" style="align-items:start">
      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;gap:8px;flex-wrap:wrap">
          <div>
            <h3 style="margin:0">📝 Track B · Idea Watchlist (${wl.length}/50 · Zero-Clone)</h3>
            <div style="font-size:11.5px;color:var(--muted);margin-top:2px">Các repo ngoài lề hay để tham khảo khi mở dự án mới — tuyệt đối không clone/cài cho tới khi bạn chọn Promote. Lưu đồng bộ tại <code>${esc(d.watchlist_md_path || 'knowledge-base/tech-radar/github-watchlist.md')}</code>.</div>
          </div>
          <button type="button" class="btn btn-xs" id="ri-wl-sync-stars-btn" ${state.busy ? 'disabled' : ''}>⭐ Sync My GitHub Stars</button>
        </div>
        <div style="display:flex;flex-direction:column;gap:8px;max-height:520px;overflow:auto">
          ${wl.map((w) => `
            <div style="padding:8px 10px;border:1px solid var(--border);border-radius:8px;font-size:12px">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
                <div>
                  <a href="${esc(safeUrl(w.repo_url))}" target="_blank" rel="noopener noreferrer" style="font-weight:700">${esc(w.repo_full_name)}</a>
                  <span style="color:var(--muted);margin-left:6px">⭐ ${fmtNum(w.stars)}${w.star_velocity > 0 ? ` (+${w.star_velocity})` : ''} · ${esc(w.language || '—')}</span>
                </div>
                <div style="display:flex;gap:4px">
                  <button type="button" class="btn btn-xs btn-primary" data-ri-wl-apply="${esc(w.repo_url)}" data-ri-wl-name="${esc(w.repo_full_name)}" ${state.busy ? 'disabled' : ''} title="Mở cổng Apply vào dự án hiện tại/tương lai">🚀 Apply</button>
                  <button type="button" class="btn btn-xs" data-ri-wl-bp="${esc(w.repo_full_name)}" ${state.busy ? 'disabled' : ''} title="Rút gọn thành Architectural Blueprint (0-Disk)">🏛️ Blueprint</button>
                  <button type="button" class="btn btn-xs" data-ri-wl-trial="${esc(w.repo_full_name)}" ${state.busy ? 'disabled' : ''}>⚔️ Trial</button>
                  <button type="button" class="btn btn-xs" data-ri-wl-dismiss="${esc(w.repo_full_name)}" ${state.busy ? 'disabled' : ''}>🚫</button>
                </div>
              </div>
              <div style="color:var(--text);margin-top:4px">${esc(w.why_useful || '—')}</div>
              ${w.future_trigger ? `<div style="font-size:11px;color:var(--yellow);margin-top:3px">⚡ Trigger: ${esc(w.future_trigger)}</div>` : ''}
            </div>
          `).join('') || '<div style="color:var(--muted);font-size:12px;padding:16px;text-align:center">Chưa có repo nào trong Track B Watchlist. Bấm <strong>⭐ Sync My GitHub Stars</strong> hoặc <strong>🚀 Daily Scout</strong> để thu thập!</div>'}
        </div>
      </div>

      <!-- AI Agent Tooling Brief Preview -->
      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
          <h3 style="margin:0">🤖 Factory Tooling Brief (Injected vào AI Agents)</h3>
          ${pill(`~${briefTok} tokens`, 'var(--cyan)')}
        </div>
        <div style="font-size:12px;color:var(--muted);margin-bottom:10px">
          Đoạn tóm tắt siêu gọn này được tự động bơm vào <code>ContextCompiler</code> &amp; <code>Planning Chat</code> để mọi AI Agent ưu tiên dùng đúng Slot Champions + Essential stack và tránh các tool đã thua Trial / bị chặn bảo mật.
        </div>
        <pre style="white-space:pre-wrap;font-size:11.5px;line-height:1.5;background:var(--bg);border:1px solid var(--border);border-radius:8px;padding:10px;max-height:420px;overflow:auto;margin:0">${esc(brief || '(Chưa có dữ liệu)')}</pre>
      </div>
    </div>
  `;

  host.querySelector('#ri-wl-sync-stars-btn')?.addEventListener('click', () => syncStarred());
  host.querySelectorAll('[data-ri-wl-apply]').forEach((btn) => {
    btn.addEventListener('click', () => openApplyModal({
      repoUrl: btn.dataset.riWlApply,
      name: btn.dataset.riWlName,
      defaultMode: 'adopt_pattern',
    }));
  });
  host.querySelectorAll('[data-ri-wl-bp]').forEach((btn) => {
    btn.addEventListener('click', () => distillBlueprint(btn.dataset.riWlBp, ''));
  });
  host.querySelectorAll('[data-ri-wl-trial]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const repo = btn.dataset.riWlTrial;
      const defaultSlot = slots[0]?.slot_key || 'agent-skills-orchestration';
      const chosen = window.prompt(
        `Chọn Capability Slot cho ${repo} (${slots.map((s) => s.slot_key).join(', ')}):`,
        defaultSlot,
      );
      if (chosen && chosen.trim()) {
        evaluateRepo(repo, chosen.trim(), { runArena: true });
      }
    });
  });
  host.querySelectorAll('[data-ri-wl-dismiss]').forEach((btn) => {
    btn.addEventListener('click', () => rejectCandidate(btn.dataset.riWlDismiss));
  });
}

function syncTabVisibility() {
  const isReg = state.activeTab === 'registry';
  const show = (id, visible) => {
    const el = document.getElementById(id);
    if (el) el.style.display = visible ? '' : 'none';
  };
  if (isReg) {
    // Respect current detail/compare/list subview inside registry tab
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
  show('res-tab-blueprints', state.activeTab === 'blueprints');
  show('res-tab-slots', state.activeTab === 'slots');
  show('res-tab-discovery', state.activeTab === 'discovery');
  show('res-tab-watchlist', state.activeTab === 'watchlist');
}

export function switchTab(tabId) {
  state.activeTab = tabId || 'registry';
  renderTabsBar();
  syncTabVisibility();
  if (state.activeTab === 'blueprints') renderBlueprintsTab();
  else if (state.activeTab === 'slots') renderSlotsTab();
  else if (state.activeTab === 'discovery') renderDiscoveryTab();
  else if (state.activeTab === 'watchlist') renderWatchlistTab();
}

export async function refresh() {
  try {
    const { ok, data } = await riApi('/api/resources/intelligence');
    if (ok) {
      state.intel = data;
      renderTabsBar();
      renderDriftBanner();
      if (state.activeTab === 'blueprints') renderBlueprintsTab();
      else if (state.activeTab === 'slots') renderSlotsTab();
      else if (state.activeTab === 'discovery') renderDiscoveryTab();
      else if (state.activeTab === 'watchlist') renderWatchlistTab();
    }
  } catch (_) {}
}

async function runBusy(btnId, busyText, fn) {
  state.busy = true;
  const btn = btnId ? document.getElementById(btnId) : null;
  const orig = btn ? btn.textContent : '';
  if (btn) {
    btn.disabled = true;
    btn.textContent = busyText;
  }
  try {
    return await fn();
  } finally {
    state.busy = false;
    if (btn) {
      btn.disabled = false;
      btn.textContent = orig;
    }
    await refresh();
    if (typeof window.loadResources === 'function') {
      await window.loadResources();
    }
  }
}

export async function syncStarred() {
  return runBusy('sync-stars-btn', '⏳ Syncing Stars...', async () => {
    const { ok, data } = await riApi('/api/resources/sync-starred', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ limit: 30 }),
    });
    if (ok) {
      showToast(`⭐ Đã đồng bộ ${data.fetched || 0} repo starred (Track A: ${data.direct_code || 0}, Watchlist: ${data.watchlisted || 0})`);
    } else {
      showToast('❌ Sync Stars lỗi: ' + (data.error || 'Unknown'), 'var(--red)');
    }
  });
}

export async function runDailyScout({ dryRun = false } = {}) {
  return runBusy('daily-scout-btn', dryRun ? '⏳ Dry-Run...' : '⏳ Scouting...', async () => {
    const { ok, data } = await riApi('/api/resources/scout/run', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ dry_run: dryRun, max_arena_trials: 2 }),
    });
    if (ok) {
      const r = data.run || {};
      showToast(`🚀 Scout xong (${r.status}): ${r.candidates_found || 0} repo · Arena wins: ${r.arena_wins || 0} · Watchlist: ${r.watchlist_count || 0}`);
    } else {
      showToast('❌ Daily Scout lỗi: ' + (data.error || 'Unknown'), 'var(--red)');
    }
  });
}

export async function findByGoal(goal) {
  if (!goal) {
    showToast('Nhập mục tiêu cần tìm trước nhé', 'var(--yellow)');
    return;
  }
  state.busy = true;
  renderDiscoveryTab();
  try {
    const { ok, data } = await riApi('/api/resources/scout/goal', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ goal, max_results: 8, run_pre_audit: false }),
    });
    state.goalResult = data;
    if (ok) {
      showToast(`🧭 Tìm thấy ${(data.github_candidates || []).length} repo GitHub + ${(data.local_recommendations || []).length} sẵn có`);
    } else {
      showToast('❌ Goal Finder lỗi: ' + (data.error || 'Unknown'), 'var(--red)');
    }
  } finally {
    state.busy = false;
    await refresh();
    renderDiscoveryTab();
  }
}

export async function evaluateRepo(repoUrl, slotKey = '', { runArena = true, preAuditOnly = false } = {}) {
  if (!repoUrl) {
    showToast('Nhập URL GitHub hoặc owner/repo', 'var(--yellow)');
    return;
  }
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
      showToast('❌ Evaluate lỗi: ' + (data.error || 'Unknown'), 'var(--red)');
      return;
    }
    if (preAuditOnly) {
      const pa = data.pre_audit || {};
      const st = pa.structure || {};
      showToast(
        `🛡️ Pre-Audit ${data.repo_full_name}: risk=${pa.risk_level || 'low'} · files=${st.files_count || 0} · tests=${st.has_tests ? 'yes' : 'no'} · skill=${st.has_skill_md ? 'yes' : 'no'}`,
        pa.ok ? undefined : 'var(--red)',
      );
      return;
    }
    const verdict = (data.arena && data.arena.verdict) || (data.candidate && data.candidate.track) || 'done';
    if (verdict === 'promoted_new_champion') {
      showToast(`🏆 ${data.candidate.repo_full_name} thắng Arena & trở thành Champion mới!`);
    } else if (verdict === 'smoke_passed_needs_benchmark') {
      showToast(`🧪 ${data.candidate.repo_full_name} pass Smoke (syntax_only) — chờ benchmark thật hoặc duyệt Promote thủ công`, 'var(--yellow)');
    } else if (verdict === 'safety_failed') {
      showToast(`🚫 ${data.candidate.repo_full_name} bị chặn bởi Zero-Trust Safety Gate!`, 'var(--red)');
    } else {
      showToast(`⚔️ Đã đánh giá ${data.candidate?.repo_full_name || repoUrl}: ${verdict}`);
    }
  });
}

export async function promoteCandidate(repoFullName, slotKey) {
  return runBusy('', '', async () => {
    const { ok, data } = await riApi('/api/resources/scout/promote', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ repo_full_name: repoFullName, slot_key: slotKey, install_wrapper: false }),
    });
    if (ok) {
      showToast(`🏆 Đã promote ${repoFullName} → Champion slot '${slotKey}' & đồng bộ Registry!`);
    } else {
      showToast('❌ Promote lỗi: ' + (data.error || 'Unknown'), 'var(--red)');
    }
  });
}

export async function installWrapper(slotKey, resourceId) {
  return runBusy('', '', async () => {
    const { ok, data } = await riApi('/api/resources/scout/install', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ slot_key: slotKey, resource_id: resourceId }),
    });
    if (ok) {
      showToast(`📦 Đã cài wrapper trên WD_BLACK: ${data.install_path}`);
    } else {
      showToast('❌ Install wrapper lỗi: ' + (data.error || 'Unknown'), 'var(--red)');
    }
  });
}

export async function rejectCandidate(repoFullName) {
  return runBusy('', '', async () => {
    const { ok, data } = await riApi('/api/resources/scout/reject', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ repo_full_name: repoFullName }),
    });
    if (ok) {
      showToast(`🚫 Đã ẩn ${repoFullName} (cooldown 60 ngày)`);
    } else {
      showToast('❌ Reject lỗi: ' + (data.error || 'Unknown'), 'var(--red)');
    }
  });
}

export async function distillBlueprint(repoUrl, customTakeaway = '') {
  if (!repoUrl) {
    showToast('Nhập URL GitHub hoặc owner/repo để trích xuất Blueprint', 'var(--yellow)');
    return;
  }
  return runBusy('ri-bp-distill-btn', '⏳ Distilling (0-Disk)...', async () => {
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
      const bp = data.blueprint;
      showToast(`🏛️ Đã trích xuất Blueprint ${bp.repo_full_name} (${(bp.architecture_layers || []).length} tầng kiến trúc · lưu KB)`);
    } else {
      showToast('❌ Distill Blueprint lỗi: ' + (data.error || 'Unknown'), 'var(--red)');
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
      showToast(`🧹 Anti-Entropy xong · Dọn ${data.sandbox_clones_swept || 0} clone rác · Retired: ${(data.retired_overflow || []).length}`);
    } else {
      showToast('❌ Prune lỗi: ' + (data.error || 'Unknown'), 'var(--red)');
    }
  });
}

export function getSlotForResource(res) {
  if (!res) return null;
  if (res.capability_slot) return res.capability_slot;
  const slots = (state.intel && state.intel.slot_matrix) || [];
  const url = String(res.url || '').replace(/\/+$/, '').toLowerCase();
  const idLower = String(res.id || '').toLowerCase();
  for (const s of slots) {
    const p = s.primary;
    if (!p) continue;
    const pUrl = String(p.repo_url || '').replace(/\/+$/, '').toLowerCase();
    const pId = String(p.resource_id || '').toLowerCase();
    if ((pUrl && url && pUrl === url) || pId === idLower || pId.endsWith('/' + idLower)) {
      return s.slot_key;
    }
  }
  return null;
}

export async function openApplyModal({ resourceId = '', repoUrl = '', name = '', targetProject = '', defaultMode = '' } = {}) {
  const modal = document.getElementById('apply-resource-modal');
  if (!modal) return;
  const regList = (window.resData && window.resData.resources) || [];
  const res = regList.find((r) => (resourceId && r.id === resourceId) || (repoUrl && r.url && r.url.toLowerCase() === repoUrl.toLowerCase())) || null;

  const displayName = name || (res && res.name) || repoUrl || resourceId;
  const finalUrl = repoUrl || (res && res.url) || '';
  const ds = (res && res.deep_summary) || {};
  const how = ds.how_to_apply || {};
  const fitList = Array.isArray(ds.applicable_projects) ? ds.applicable_projects : [];

  state.applyCtx = { resourceId: (res && res.id) || resourceId, repoUrl: finalUrl, name: displayName };

  // Fetch project list if not already cached in global `projects`
  let projList = Array.isArray(window.projects) && window.projects.length ? window.projects : [];
  if (!projList.length) {
    try {
      const r = await riApi('/api/projects');
      if (Array.isArray(r.data)) projList = r.data;
    } catch (_) {}
  }

  const titleEl = document.getElementById('ap-title');
  if (titleEl) titleEl.textContent = `🚀 Mở cổng Apply: ${displayName}`;
  const sumEl = document.getElementById('ap-summary');
  if (sumEl) {
    sumEl.innerHTML = `
      <div>${esc(ds.tldr || (res && res.description) || 'Tạo Playbook tích hợp sạch & mở Planning Chat để AI Agent áp dụng vào dự án.')}</div>
      ${how.quick_start_cmd ? `<div style="margin-top:4px">⚡ Quick cmd: <code style="background:var(--bg);padding:2px 6px;border-radius:4px">${esc(how.quick_start_cmd)}</code></div>` : ''}
    `;
  }

  const sel = document.getElementById('ap-project');
  if (sel) {
    const fitNames = new Set(fitList.map((f) => f.project));
    const opts = [];
    if (fitList.length) {
      opts.push('<optgroup label="⭐ Gợi ý khớp tự động từ README/Code">');
      fitList.forEach((f) => {
        opts.push(`<option value="${esc(f.project)}">⭐ ${esc(f.project)} [${esc(f.status)}] — ${esc(f.reason || '')}</option>`);
      });
      opts.push('</optgroup>');
    }
    opts.push('<optgroup label="📁 Các dự án SoftwareFactory hiện tại">');
    projList
      .filter((p) => p.status !== 'archived' && !fitNames.has(p.name))
      .sort((a, b) => (a.status === 'active' ? -1 : 1) - (b.status === 'active' ? -1 : 1) || a.name.localeCompare(b.name))
      .forEach((p) => {
        opts.push(`<option value="${esc(p.name)}">${esc(p.name)} [${esc(p.status)}]${p.category ? ' · ' + esc(p.category) : ''}</option>`);
      });
    if (!fitNames.has('factory')) {
      opts.push('<option value="factory">🏭 factory (SoftwareFactory Control Plane)</option>');
    }
    opts.push('</optgroup>');
    opts.push('<optgroup label="🔮 Tương lai">');
    opts.push('<option value="__future__">🔮 Dự án / Tính năng tương lai (Lưu Apply Playbook tái sử dụng)</option>');
    opts.push('</optgroup>');
    sel.innerHTML = opts.join('');
    if (targetProject) {
      sel.value = targetProject;
    } else if (fitList.length) {
      sel.value = fitList[0].project;
    }
  }

  const modeSel = document.getElementById('ap-mode');
  if (modeSel) {
    if (defaultMode) modeSel.value = defaultMode;
    else if (how.mode === 'direct_cli_or_pkg' || how.mode === 'agent_skill_plugin') modeSel.value = 'integrate_tool';
    else modeSel.value = 'adopt_pattern';
  }

  const goalEl = document.getElementById('ap-goal');
  if (goalEl) goalEl.value = '';
  const resEl = document.getElementById('ap-result');
  if (resEl) {
    resEl.style.display = 'none';
    resEl.innerHTML = '';
  }

  modal.classList.add('show');
}

export function hideApplyModal() {
  document.getElementById('apply-resource-modal')?.classList.remove('show');
}

export async function submitApplyGate(action = 'open_agent_chat') {
  const ctx = state.applyCtx;
  if (!ctx) return;
  const targetProject = document.getElementById('ap-project')?.value || '__future__';
  const applyMode = document.getElementById('ap-mode')?.value || 'adopt_pattern';
  const customGoal = document.getElementById('ap-goal')?.value?.trim() || '';
  const effAction = targetProject === '__future__' ? 'save_playbook' : action;

  const btnId = effAction === 'open_agent_chat' ? 'ap-open-chat-btn' : 'ap-save-pb-btn';
  const btn = document.getElementById(btnId);
  const orig = btn ? btn.textContent : '';
  if (btn) {
    btn.disabled = true;
    btn.textContent = '⏳ Đang tạo cổng Apply...';
  }
  try {
    const { ok, data } = await riApi('/api/resources/apply', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        resource_id: ctx.resourceId,
        repo_url: ctx.repoUrl,
        target_project: targetProject,
        apply_mode: applyMode,
        custom_goal: customGoal,
        action: effAction,
      }),
    });
    const resEl = document.getElementById('ap-result');
    if (!ok) {
      showToast('❌ Apply lỗi: ' + (data.error || 'Unknown'), 'var(--red)');
      return;
    }
    showToast(`🚀 Đã mở cổng Apply → ${targetProject}!`);
    if (resEl) {
      resEl.style.display = 'block';
      resEl.innerHTML = `
        <div style="font-weight:700;color:var(--green);margin-bottom:6px">✅ Đã tạo Apply Playbook thành công!</div>
        <div style="margin-bottom:6px">📄 Playbook: <code>${esc(data.playbook_path)}</code></div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:8px">
          ${data.conversation_id ? `<button type="button" class="btn btn-sm btn-primary" id="ap-go-chat-btn">💬 Mở Planning Chat ngay ↗</button>` : ''}
          <button type="button" class="btn btn-sm" id="ap-copy-prompt-btn">📋 Copy Agent Prompt</button>
        </div>
      `;
      resEl.querySelector('#ap-go-chat-btn')?.addEventListener('click', () => {
        hideApplyModal();
        if (typeof window.navigateTo === 'function') {
          window.navigateTo('dashboard', { convId: data.conversation_id });
        } else if (data.conversation_url) {
          window.location.href = data.conversation_url;
        }
      });
      resEl.querySelector('#ap-copy-prompt-btn')?.addEventListener('click', async () => {
        try {
          await navigator.clipboard.writeText(data.apply_prompt || '');
          showToast('📋 Đã copy Agent Prompt vào clipboard!');
        } catch (_) {
          showToast('Không thể copy tự động — xem trong Playbook', 'var(--yellow)');
        }
      });
    }
    if (typeof window.loadResources === 'function') await window.loadResources();
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = orig;
    }
  }
}

window.sfResourceIntel = {
  refresh,
  switchTab,
  syncStarred,
  runDailyScout,
  findByGoal,
  evaluateRepo,
  distillBlueprint,
  openApplyModal,
  hideApplyModal,
  submitApplyGate,
  promoteCandidate,
  installWrapper,
  rejectCandidate,
  pruneEntropy,
  getSlotForResource,
};

// Wire top-bar & Apply modal buttons once DOM is ready
document.addEventListener('DOMContentLoaded', () => {
  document.getElementById('sync-stars-btn')?.addEventListener('click', () => syncStarred());
  document.getElementById('daily-scout-btn')?.addEventListener('click', () => runDailyScout({ dryRun: false }));
  document.getElementById('ap-cancel-btn')?.addEventListener('click', () => hideApplyModal());
  document.getElementById('ap-save-pb-btn')?.addEventListener('click', () => submitApplyGate('save_playbook'));
  document.getElementById('ap-open-chat-btn')?.addEventListener('click', () => submitApplyGate('open_agent_chat'));
});
