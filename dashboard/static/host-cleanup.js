/**
 * SoftwareFactory — Auto-Cleanup & RAM Advisor UI Module
 * ======================================================
 * Integrates into the `💾 Storage & Resource Guard` page (`#page-storage`):
 *  - Sub-tab switcher: Storage & WD_BLACK Guard | Auto-Cleanup & RAM Advisor
 *  - Live macOS RAM, Compressor, Swap, Uptime & Top RAM consumers telemetry
 *  - 3-tier actionable cleanup advisor (Safe Auto 100% / Manual Confirm / Guided Sudo)
 *  - Persistent Auto-Cleanup schedule & threshold policy editor
 *  - Cleanup execution audit history + Dry-Run preview
 */

const state = {
  activeSubTab: 'storage', // 'storage' | 'cleanup'
  data: null,
  loading: false,
  busy: false,
  dryRunReport: null,
};

function esc(v) {
  return String(v ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function fmtMb(mb) {
  const n = Number(mb || 0);
  if (!Number.isFinite(n) || n <= 0) return '0 MB';
  if (n >= 1024) return `${(n / 1024).toFixed(2)} GB`;
  return `${Math.round(n)} MB`;
}

function fmtBytes(bytes) {
  const b = Number(bytes || 0);
  if (!Number.isFinite(b) || b <= 0) return '0 B';
  if (b >= 1024 ** 3) return `${(b / (1024 ** 3)).toFixed(2)} GB`;
  if (b >= 1024 ** 2) return `${(b / (1024 ** 2)).toFixed(1)} MB`;
  if (b >= 1024) return `${Math.round(b / 1024)} KB`;
  return `${Math.round(b)} B`;
}

function fmtEta(mins) {
  if (mins == null) return 'Đang tắt';
  const m = Number(mins);
  if (m <= 1) return 'Trong chu kỳ bảo trì kế tiếp (≤ 30p)';
  if (m >= 60) {
    const h = Math.floor(m / 60);
    const r = m % 60;
    return r ? `~${h} giờ ${r} phút nữa` : `~${h} giờ nữa`;
  }
  return `~${m} phút nữa`;
}

function notify(msg, color) {
  if (typeof window.toast === 'function') {
    window.toast(msg, color);
  }
}

async function hcApi(url, opts = {}) {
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
  return `<span class="mono" style="display:inline-flex;align-items:center;gap:4px;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:600;border:1px solid color-mix(in srgb, ${color} 42%, var(--border));color:${color};background:color-mix(in srgb, ${color} 11%, transparent)">${esc(text)}</span>`;
}

function copyText(text) {
  const raw = String(text || '');
  if (!raw) return;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(raw).then(
      () => notify('📋 Đã copy lệnh Terminal vào clipboard!'),
      () => fallbackCopy(raw),
    );
  } else {
    fallbackCopy(raw);
  }
}

function fallbackCopy(raw) {
  try {
    const ta = document.createElement('textarea');
    ta.value = raw;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    document.execCommand('copy');
    document.body.removeChild(ta);
    notify('📋 Đã copy lệnh Terminal vào clipboard!');
  } catch (_) {
    notify('⚠️ Không copy tự động được — hãy bôi đen lệnh để copy', 'var(--yellow)');
  }
}

function renderSubTabs() {
  const host = document.getElementById('storage-subtabs');
  if (!host) return;
  const s = (state.data && state.data.summary) || {};
  const m = (state.data && state.data.memory) || {};
  const pol = (state.data && state.data.policy) || {};
  const actCount = Number(s.actionable_total || 0);
  const ramPct = m.memory_free_pct != null ? `${m.memory_free_pct}% RAM free` : '';
  const reclaimParts = [];
  if ((s.reclaimable_ram_mb || 0) >= 50) reclaimParts.push(`${fmtMb(s.reclaimable_ram_mb)} RAM`);
  if ((s.reclaimable_disk_bytes || 0) >= 1024 * 1024) reclaimParts.push(`${fmtBytes(s.reclaimable_disk_bytes)} SSD`);

  const badgeHtml = actCount > 0
    ? pill(`${actCount} đề xuất${reclaimParts.length ? ' · ' + reclaimParts.join(' + ') : ''}`, (s.safe_auto_count || 0) > 0 ? 'var(--yellow)' : 'var(--accent)')
    : (state.data ? pill('✓ Gọn', 'var(--green)') : '');

  host.innerHTML = `
    <div class="ri-tabs-bar" role="tablist" aria-label="Storage and Cleanup tabs">
      <div class="kz-tabs" style="border-bottom:none;padding:0;background:transparent">
        <button type="button" role="tab" aria-selected="${state.activeSubTab === 'storage' ? 'true' : 'false'}" class="kz-tab ${state.activeSubTab === 'storage' ? 'is-active' : ''}" data-hc-tab="storage">
          Storage &amp; WD_BLACK
        </button>
        <button type="button" role="tab" aria-selected="${state.activeSubTab === 'cleanup' ? 'true' : 'false'}" class="kz-tab ${state.activeSubTab === 'cleanup' ? 'is-active' : ''}" data-hc-tab="cleanup">
          Auto-Cleanup &amp; RAM${actCount > 0 ? ` <span class="kz-tab-count mono">${actCount}</span>` : ''}
        </button>
      </div>
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:4px 0">
        ${badgeHtml}
        ${state.activeSubTab === 'storage' && ramPct ? `<span class="mono" style="font-size:11px;color:var(--muted)">${esc(ramPct)} · Auto ${pol.auto_enabled ? 'ON' : 'OFF'}</span>` : ''}
      </div>
    </div>
  `;

  host.querySelectorAll('[data-hc-tab]').forEach((btn) => {
    btn.addEventListener('click', () => switchSubTab(btn.dataset.hcTab));
  });
}

function renderStorageQuickStrip() {
  const host = document.getElementById('storage-cleanup-strip');
  if (!host) return;
  if (!state.data) {
    host.style.display = 'none';
    return;
  }
  const m = state.data.memory || {};
  const s = state.data.summary || {};
  const pol = state.data.policy || {};
  const statusColor = m.status === 'critical' ? 'var(--red)' : m.status === 'warn' ? 'var(--yellow)' : 'var(--green)';
  const safeCount = Number(s.safe_auto_count || 0);
  const totalCount = Number(s.actionable_total || 0);

  // Only surface the quick strip when RAM is under pressure or actionable cleanup exists.
  if (totalCount === 0 && m.status === 'healthy') {
    host.style.display = 'none';
    host.innerHTML = '';
    return;
  }

  host.style.display = 'flex';
  host.innerHTML = `
    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;min-width:0">
      <span class="live-dot" style="background:${statusColor};box-shadow:0 0 6px ${statusColor};margin-right:0"></span>
      <strong style="color:var(--text)">RAM ${m.memory_free_pct != null ? m.memory_free_pct + '% free' : fmtMb(m.available_mb)}</strong>
      <span>· Swap ${esc(fmtMb(m.swap_used_mb))}</span>
      ${totalCount > 0 ? `<span>· <strong style="color:var(--yellow)">${totalCount} đề xuất dọn</strong></span>` : ''}
    </div>
    <div style="display:flex;gap:6px;flex-wrap:wrap;flex-shrink:0">
      ${safeCount > 0 ? `<button type="button" class="btn btn-xs btn-primary" id="hc-strip-safe-btn" ${state.busy ? 'disabled' : ''}>Dọn ngay (${safeCount})</button>` : ''}
      <button type="button" class="btn btn-xs" id="hc-strip-open-btn">Xem chi tiết →</button>
    </div>
  `;

  host.querySelector('#hc-strip-open-btn')?.addEventListener('click', () => switchSubTab('cleanup'));
  host.querySelector('#hc-strip-safe-btn')?.addEventListener('click', () => runCleanup({ mode: 'safe_auto', dryRun: false }));
}

function syncSubTabVisibility() {
  const mainEl = document.getElementById('storage-main');
  const panelEl = document.getElementById('storage-cleanup-panel');
  const docEl = document.getElementById('storage-doc-container');
  const inDoc = docEl && docEl.style.display !== 'none';
  if (inDoc) return;
  if (mainEl) mainEl.style.display = state.activeSubTab === 'storage' ? '' : 'none';
  if (panelEl) panelEl.style.display = state.activeSubTab === 'cleanup' ? '' : 'none';
}

function renderEvidenceDetails(p) {
  const ev = Array.isArray(p.evidence) ? p.evidence : [];
  if (!ev.length) return '';

  if (p.id === 'orphan_verify_servers') {
    return `
      <details style="margin-top:8px">
        <summary style="cursor:pointer;font-size:11.5px;color:var(--accent)">Xem chi tiết ${ev.length} tiến trình mồ côi</summary>
        <div class="table-wrap" style="margin-top:6px">
          <table>
            <thead><tr><th>Project</th><th>PID(s)</th><th>Port</th><th>RAM</th><th>Treo</th></tr></thead>
            <tbody>
              ${ev.map((o) => `
                <tr>
                  <td><strong>${esc(o.project)}</strong></td>
                  <td class="mono">${esc((o.pids || []).join(', '))}</td>
                  <td class="mono">${(o.ports || []).length ? esc(o.ports.map((x) => ':' + x).join(', ')) : '—'}</td>
                  <td class="mono" style="color:var(--yellow)">${esc(fmtMb(o.mem_mb))}</td>
                  <td class="mono">${esc(o.etime || '—')}</td>
                </tr>
              `).join('')}
            </tbody>
          </table>
        </div>
      </details>
    `;
  }

  if (p.id === 'orphan_preview_chrome') {
    return `
      <details style="margin-top:8px" open>
        <summary style="cursor:pointer;font-size:11.5px;color:var(--accent)">Xem chi tiết ${ev.length} cụm Chrome preview/test mồ côi</summary>
        <div class="table-wrap" style="margin-top:6px">
          <table>
            <thead><tr><th>Phiên / Profile</th><th>Nguồn / Chế độ</th><th>PID (+helpers)</th><th>RAM</th><th>Treo</th><th style="text-align:right">Thao tác</th></tr></thead>
            <tbody>
              ${ev.map((b) => `
                <tr>
                  <td title="${esc(b.user_data_dir || b.cmd || '')}">
                    <strong>${esc(b.profile)}</strong>
                    <div class="mono" style="font-size:10.5px;color:var(--muted)">${esc(b.browser || 'Chrome')}</div>
                  </td>
                  <td>
                    <div style="font-size:11.5px">${esc(b.caller_label || 'PPID=1')}</div>
                    <span class="mono" style="font-size:10.5px;color:var(--muted)">${esc(b.mode || 'headless')}</span>
                  </td>
                  <td class="mono">${esc(b.root_pid)} <span style="color:var(--muted)">(+${esc(b.helper_count || 0)})</span></td>
                  <td class="mono" style="color:var(--yellow)"><strong>${esc(fmtMb(b.mem_mb))}</strong></td>
                  <td class="mono">${esc(b.etime_human || b.etime || '—')}</td>
                  <td style="text-align:right">
                    <button type="button" class="btn btn-xs" data-hc-safe-id="orphan_preview_chrome" data-hc-sub="${esc(b.root_pid)}" ${state.busy ? 'disabled' : ''}>⏹ Dừng</button>
                  </td>
                </tr>
              `).join('')}
            </tbody>
          </table>
        </div>
      </details>
    `;
  }

  if (p.id === 'orphan_test_runners') {
    return `
      <details style="margin-top:8px" open>
        <summary style="cursor:pointer;font-size:11.5px;color:var(--accent)">Xem chi tiết ${ev.length} tiến trình test bị treo</summary>
        <div class="table-wrap" style="margin-top:6px">
          <table>
            <thead><tr><th>Project / Runner</th><th>Test file</th><th>PID</th><th>RAM</th><th>Treo</th><th style="text-align:right">Thao tác</th></tr></thead>
            <tbody>
              ${ev.map((t) => `
                <tr>
                  <td>
                    <strong>${esc(t.project)}</strong>
                    <div class="mono" style="font-size:10.5px;color:var(--muted)">${esc(t.runner || 'test')}</div>
                  </td>
                  <td class="mono" style="font-size:11px;max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(t.cmd || t.test_target || '')}">${esc(t.test_target || '—')}</td>
                  <td class="mono">${esc(t.root_pid)}</td>
                  <td class="mono" style="color:var(--yellow)">${esc(fmtMb(t.mem_mb))}</td>
                  <td class="mono">${esc(t.etime_human || t.etime || '—')}</td>
                  <td style="text-align:right">
                    <button type="button" class="btn btn-xs" data-hc-safe-id="orphan_test_runners" data-hc-sub="${esc(t.root_pid)}" ${state.busy ? 'disabled' : ''}>⏹ Dừng</button>
                  </td>
                </tr>
              `).join('')}
            </tbody>
          </table>
        </div>
      </details>
    `;
  }

  if (p.id === 'ide_oversized_logs_scratch') {
    return `
      <details style="margin-top:8px">
        <summary style="cursor:pointer;font-size:11.5px;color:var(--accent)">Xem ${ev.length} file/thư mục tạm vượt ngưỡng</summary>
        <div style="margin-top:6px;display:flex;flex-direction:column;gap:4px">
          ${ev.map((item) => `
            <div style="display:flex;justify-content:space-between;gap:8px;font-size:11.5px;padding:5px 8px;background:var(--bg);border:1px solid var(--border);border-radius:6px">
              <span class="mono" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(item.path)}">${esc(item.path)}</span>
              <strong class="mono" style="color:var(--yellow);flex-shrink:0">${esc(item.size_human)}</strong>
            </div>
          `).join('')}
        </div>
      </details>
    `;
  }

  if (p.id === 'idle_desktop_apps') {
    return `
      <div style="margin-top:8px;display:flex;flex-direction:column;gap:6px">
        ${ev.map((a) => `
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:7px 10px;background:var(--bg);border:1px solid var(--border);border-radius:6px;flex-wrap:wrap">
            <div style="font-size:12px">
              <strong>${esc(a.app_name)}</strong>
              <span class="mono" style="margin-left:6px">${esc(fmtMb(a.mem_mb))} · ${a.procs_count} proc · mở ${esc(a.etime_human)} · CPU ${a.cpu}%</span>
            </div>
            <button type="button" class="btn btn-xs" data-hc-manual-id="idle_desktop_apps" data-hc-sub="${esc(a.app_name)}" data-hc-label="thoát êm ứng dụng ${esc(a.app_name)} (${esc(fmtMb(a.mem_mb))})" ${state.busy ? 'disabled' : ''}>
              ⏹ Thoát ${esc(a.app_name)}
            </button>
          </div>
        `).join('')}
      </div>
    `;
  }

  if (p.id === 'stale_dev_servers') {
    return `
      <div style="margin-top:8px;display:flex;flex-direction:column;gap:6px">
        ${ev.map((d) => `
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:7px 10px;background:var(--bg);border:1px solid var(--border);border-radius:6px;flex-wrap:wrap">
            <div style="font-size:12px;min-width:0">
              <strong>${esc(d.label)}</strong>
              <span class="mono" style="margin-left:6px">PID ${esc(d.root_pid)}${(d.ports || []).length ? ' · :' + esc(d.ports.join(', :')) : ''} · ${esc(fmtMb(d.mem_mb))} · ${esc(d.etime_human)}</span>
            </div>
            <button type="button" class="btn btn-xs" data-hc-manual-id="stale_dev_servers" data-hc-sub="${esc(d.root_pid)}" data-hc-label="dừng ${esc(d.label)} (PID ${esc(d.root_pid)})" ${state.busy ? 'disabled' : ''}>
              ⏹ Dừng
            </button>
          </div>
        `).join('')}
      </div>
    `;
  }

  if (p.id === 'heavy_browsers') {
    return `
      <div style="margin-top:8px;display:flex;flex-direction:column;gap:6px">
        ${ev.map((b) => {
          const subKey = b.kind === 'chrome_profile' ? `chrome:${b.profile}` : b.kind;
          return `
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:7px 10px;background:var(--bg);border:1px solid var(--border);border-radius:6px;flex-wrap:wrap">
              <div style="font-size:12px">
                <strong>${esc(b.label)}</strong>
                <span class="mono" style="margin-left:6px">${esc(fmtMb(b.mem_mb))} · ${b.procs_count} proc · CPU ${b.cpu}%</span>
                <div style="font-size:11px;color:var(--muted);margin-top:2px">${esc(b.note || '')}</div>
              </div>
              <button type="button" class="btn btn-xs" data-hc-manual-id="heavy_browsers" data-hc-sub="${esc(subKey)}" data-hc-label="đóng êm ${esc(b.label)} (${esc(fmtMb(b.mem_mb))})" ${state.busy ? 'disabled' : ''}>
                ⏹ Đóng êm
              </button>
            </div>
          `;
        }).join('')}
      </div>
    `;
  }

  if (p.id === 'internal_ssd_bloat') {
    return `
      <div style="margin-top:8px;display:flex;flex-direction:column;gap:5px">
        ${ev.map((b) => `
          <div style="padding:7px 10px;background:var(--bg);border:1px solid var(--border);border-radius:6px;font-size:12px">
            <div style="display:flex;justify-content:space-between;gap:8px">
              <strong>${esc(b.label)}</strong>
              <strong class="mono" style="color:var(--yellow)">${esc(b.size_human)}</strong>
            </div>
            <div class="mono" style="font-size:11px;margin-top:2px">${esc(b.path)}</div>
            <div style="font-size:11px;color:var(--muted);margin-top:2px">${esc(b.note)}</div>
          </div>
        `).join('')}
      </div>
    `;
  }

  if (p.id === 'agy_cli_old_sessions' && ev[0]) {
    const info = ev[0];
    return `
      <div class="mono" style="margin-top:6px;font-size:11px;color:var(--muted)">
        Đường dẫn: <code>${esc(info.path)}</code> · Cũ: ${info.old_conv_files || 0} .db + ${info.old_brain_dirs || 0} brain · Giữ lại gần đây: ${info.kept_recent || 0}
      </div>
    `;
  }

  return '';
}

function renderCleanupPanel() {
  const host = document.getElementById('storage-cleanup-panel');
  if (!host) return;

  if (!state.data) {
    host.innerHTML = `<div class="card"><div class="loading"><span class="spinner"></span> Đang quét RAM, Swap, tiến trình nền và dung lượng rác...</div></div>`;
    return;
  }

  const d = state.data;
  const m = d.memory || {};
  const s = d.summary || {};
  const pol = d.policy || {};
  const proposals = Array.isArray(d.proposals) ? d.proposals : [];
  const topGroups = Array.isArray(d.top_ram_groups) ? d.top_ram_groups : [];
  const liveBrowsers = Array.isArray(d.live_browsers) ? d.live_browsers : [];
  const liveBrowserSum = d.live_browser_summary || {};
  const history = Array.isArray(d.history) ? d.history : [];

  const safeProps = proposals.filter((p) => p.tier === 'safe_auto');
  const manualProps = proposals.filter((p) => p.tier === 'manual_confirm');
  const guidedProps = proposals.filter((p) => p.tier === 'guided_sudo');

  const ramColor = m.status === 'critical' ? 'var(--red)' : m.status === 'warn' ? 'var(--yellow)' : 'var(--green)';
  const ramTotalMb = Math.max(1, (m.total_ram_gb || 24) * 1024);
  const wiredPct = Math.min(100, ((m.wired_mb || 0) / ramTotalMb) * 100);
  const activePct = Math.min(100 - wiredPct, ((m.active_mb || 0) / ramTotalMb) * 100);
  const cmprsPct = Math.min(100 - wiredPct - activePct, ((m.compressor_mb || 0) / ramTotalMb) * 100);
  const swapPct = m.swap_total_mb > 0 ? Math.min(100, Math.round((m.swap_used_mb / m.swap_total_mb) * 100)) : 0;
  const swapColor = (m.swap_used_mb || 0) >= 4096 ? 'var(--red)' : (m.swap_used_mb || 0) >= 2048 ? 'var(--yellow)' : 'var(--cyan)';

  const safeReclaimStr = [
    (s.safe_auto_ram_mb || 0) > 0 ? `${fmtMb(s.safe_auto_ram_mb)} RAM` : '',
    (s.safe_auto_disk_bytes || 0) > 0 ? `${fmtBytes(s.safe_auto_disk_bytes)} SSD` : '',
  ].filter(Boolean).join(' + ') || 'Đã gọn';

  host.innerHTML = `
    <!-- Top 3 Telemetry & Control Cards -->
    <div class="grid grid-3" style="margin-bottom:18px">
      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;margin-bottom:6px">
          <div>
            <h3 style="margin-bottom:3px">🧠 RAM Vật Lý (${esc(m.total_ram_gb || 24)} GB Unified)</h3>
            <div style="font-size:11px;color:var(--muted)">Uptime ${esc(m.uptime_days ?? '—')} ngày · Load ${(m.load_avg || []).join(' / ')}</div>
          </div>
          <span class="badge ${m.status === 'healthy' ? 'badge-active' : m.status === 'warn' ? 'badge-paused' : 'badge-danger'}">
            ${m.status === 'healthy' ? 'Healthy' : m.status === 'warn' ? 'Watch' : 'High Pressure'}
          </span>
        </div>
        <div style="display:flex;align-items:baseline;gap:10px;margin:8px 0">
          <div class="big" style="color:${ramColor}">${m.memory_free_pct != null ? m.memory_free_pct + '%' : fmtMb(m.available_mb)}</div>
          <div style="font-size:12.5px;color:var(--muted)">memory free · trống trực tiếp <strong>${esc(fmtMb(m.free_mb))}</strong></div>
        </div>
        <div class="bar-lg" style="display:flex;gap:1px" title="Wired / Active / Compressor">
          <div style="width:${wiredPct.toFixed(1)}%;background:var(--orange)" title="Wired ${esc(fmtMb(m.wired_mb))}"></div>
          <div style="width:${activePct.toFixed(1)}%;background:var(--accent)" title="Active ${esc(fmtMb(m.active_mb))}"></div>
          <div style="width:${cmprsPct.toFixed(1)}%;background:var(--purple)" title="Compressor ${esc(fmtMb(m.compressor_mb))}"></div>
        </div>
        <div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:6px;margin-top:8px;font-size:11px;color:var(--muted)">
          <span><span style="color:var(--orange)">■</span> Wired ${esc(fmtMb(m.wired_mb))}</span>
          <span><span style="color:var(--accent)">■</span> Active ${esc(fmtMb(m.active_mb))}</span>
          <span><span style="color:var(--purple)">■</span> Nén ${esc(fmtMb(m.compressor_mb))}</span>
          <span>Inactive ${esc(fmtMb(m.inactive_mb))}</span>
        </div>
      </div>

      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;margin-bottom:6px">
          <div>
            <h3 style="margin-bottom:3px">💿 Swap &amp; Top Nhóm Ngốn RAM</h3>
            <div style="font-size:11px;color:var(--muted)">Swap trên SSD nội bộ &amp; footprint thực tế</div>
          </div>
          <span class="mono" style="font-size:11px;color:${swapColor}">${swapPct}% swap</span>
        </div>
        <div style="display:flex;align-items:baseline;gap:8px;margin:6px 0">
          <div class="big" style="font-size:22px;min-height:28px;color:${swapColor}">${esc(fmtMb(m.swap_used_mb))}</div>
          <div style="font-size:12px;color:var(--muted)">/ ${esc(fmtMb(m.swap_total_mb))} file swap</div>
        </div>
        <div class="bar" style="margin-bottom:10px"><div class="bar-fill" style="width:${swapPct}%;background:${swapColor}"></div></div>
        <div style="display:flex;flex-direction:column;gap:4px;font-size:11.5px">
          ${topGroups.slice(0, 4).map((g) => `
            <div style="display:flex;justify-content:space-between;gap:8px">
              <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(g.group)} <span style="color:var(--muted)">(${g.procs})</span></span>
              <strong class="mono" style="color:var(--text);flex-shrink:0">${esc(g.mem_human)}</strong>
            </div>
          `).join('') || '<div style="color:var(--muted)">Chưa có dữ liệu tiến trình</div>'}
        </div>
      </div>

      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;margin-bottom:6px">
          <div>
            <h3 style="margin-bottom:3px">🧹 Auto-Cleanup Center</h3>
            <div style="font-size:11px;color:var(--muted)">Quét lúc ${esc(d.scanned_at || '—')} ${d.cached ? '(cached)' : '(live)'}</div>
          </div>
          <span class="badge ${pol.auto_enabled ? 'badge-active' : 'badge-paused'}">${pol.auto_enabled ? `Auto ${pol.interval_hours}g` : 'Auto OFF'}</span>
        </div>
        <div style="font-size:12.5px;line-height:1.55;margin:6px 0 10px">
          <div>An toàn 100%: <strong style="color:var(--green)">${esc(safeReclaimStr)}</strong> (${s.safe_auto_count || 0} mục)</div>
          <div style="color:var(--muted);font-size:11.5px">Cần duyệt tay: <strong>${s.manual_confirm_count || 0}</strong> · Hướng dẫn sudo: <strong>${s.guided_sudo_count || 0}</strong></div>
          <div style="color:var(--muted);font-size:11.5px;margin-top:2px">Lần tự chạy kế tiếp: <strong>${esc(fmtEta(s.next_auto_in_minutes))}</strong></div>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:auto">
          <button type="button" class="btn btn-sm btn-primary" id="hc-run-safe-all-btn" ${state.busy ? 'disabled' : ''}>Dọn An toàn 100%</button>
          <button type="button" class="btn btn-sm" id="hc-dryrun-safe-btn" ${state.busy ? 'disabled' : ''}>Dry-Run</button>
        </div>
      </div>
    </div>

    ${state.dryRunReport ? renderDryRunBanner(state.dryRunReport) : ''}

    <!-- Live Chrome / Chromium Tracker -->
    ${renderLiveBrowsersCard(liveBrowsers, liveBrowserSum)}

    <!-- Section 1: Safe Auto 100% -->
    <div class="card" style="margin-bottom:12px">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:10px">
        <h3 style="margin:0;color:var(--green)">Nhóm 1 · An toàn 100% (Tự động định kỳ &amp; 1-Click)</h3>
        <span class="mono" style="font-size:11px;color:var(--muted)">${s.safe_auto_count || 0}/${safeProps.length} cần dọn</span>
      </div>
      <div class="kz-list" style="border:1px solid var(--border);border-radius:8px;background:var(--bg)">
        ${safeProps.map((p) => {
          const reclaim = [
            p.reclaim_ram_mb > 0 ? fmtMb(p.reclaim_ram_mb) + ' RAM' : '',
            p.reclaim_disk_bytes > 0 ? p.reclaim_disk_human + ' SSD' : '',
          ].filter(Boolean).join(' + ');
          return `
            <div class="kz-row ${p.actionable ? 'is-awaiting' : ''}" style="flex-direction:column;align-items:stretch;gap:6px">
              <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;flex-wrap:wrap">
                <div style="min-width:0;flex:1">
                  <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                    <strong style="font-size:12.5px">${esc(p.title)}</strong>
                    ${p.actionable ? pill(reclaim || `${p.count} mục`, 'var(--yellow)') : pill('✓ Sạch', 'var(--green)')}
                    ${p.auto_enabled ? pill('Auto ON', 'var(--green)') : pill('Auto OFF', 'var(--muted)')}
                  </div>
                  <div style="font-size:11.5px;color:var(--muted);margin-top:3px">${esc(p.description)}</div>
                </div>
                <div style="display:flex;gap:6px;flex-shrink:0">
                  <button type="button" class="btn btn-xs" data-hc-dryrun-id="${esc(p.id)}" ${state.busy ? 'disabled' : ''}>Dry-Run</button>
                  <button type="button" class="btn btn-xs ${p.actionable ? 'btn-primary' : ''}" data-hc-safe-id="${esc(p.id)}" ${state.busy || !p.actionable ? 'disabled' : ''}>Dọn ngay</button>
                </div>
              </div>
              ${renderEvidenceDetails(p)}
            </div>
          `;
        }).join('')}
      </div>
    </div>

    <!-- Section 2: Manual Confirm Proposals -->
    ${manualProps.length ? `
      <div class="card" style="margin-bottom:12px">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:10px">
          <h3 style="margin:0;color:var(--yellow)">Nhóm 2 · Cần duyệt tay (App, Dev Server, Trình duyệt)</h3>
          ${pill(`${manualProps.length} đề xuất`, 'var(--yellow)')}
        </div>
        <div class="kz-list" style="border:1px solid var(--border);border-radius:8px;background:var(--bg)">
          ${manualProps.map((p) => `
            <div class="kz-row is-awaiting" style="flex-direction:column;align-items:stretch;gap:6px">
              <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;flex-wrap:wrap">
                <div style="min-width:0;flex:1">
                  <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                    <strong style="font-size:12.5px">${esc(p.title)}</strong>
                    ${p.reclaim_ram_mb > 0 ? pill('~' + fmtMb(p.reclaim_ram_mb) + ' RAM', 'var(--yellow)') : ''}
                  </div>
                  <div style="font-size:11.5px;color:var(--muted);margin-top:3px">${esc(p.description)}</div>
                </div>
                <div style="display:flex;gap:6px;flex-shrink:0">
                  <button type="button" class="btn btn-xs" data-hc-manual-id="${esc(p.id)}" data-hc-sub="" data-hc-label="${esc(p.title)} (~${esc(fmtMb(p.reclaim_ram_mb))})" ${state.busy ? 'disabled' : ''}>
                    Dọn cả nhóm
                  </button>
                </div>
              </div>
              ${renderEvidenceDetails(p)}
            </div>
          `).join('')}
        </div>
      </div>
    ` : `
      <div class="card cp-active-quiet" style="margin-bottom:10px;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <span style="font-size:12px;color:var(--muted)"><strong style="color:var(--green)">✓</strong> Nhóm 2 · Không có app nhàn rỗi, Docker rỗng hay dev server treo cần duyệt</span>
        ${pill('0 đề xuất', 'var(--green)')}
      </div>
    `}

    <!-- Section 3: Guided Sudo & Advisory -->
    ${guidedProps.length ? `
      <div class="card" style="margin-bottom:12px">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:10px">
          <h3 style="margin:0;color:var(--cyan)">Nhóm 3 · Hướng dẫn Terminal (sudo &amp; Hệ thống)</h3>
          ${pill(`${guidedProps.length} lưu ý`, 'var(--cyan)')}
        </div>
        <div class="kz-list" style="border:1px solid var(--border);border-radius:8px;background:var(--bg)">
          ${guidedProps.map((p) => `
            <div class="kz-row" style="flex-direction:column;align-items:stretch;gap:6px">
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                <strong style="font-size:12.5px">${esc(p.title)}</strong>
                ${p.reclaim_ram_mb > 0 ? pill('~' + fmtMb(p.reclaim_ram_mb) + ' RAM', 'var(--cyan)') : ''}
                ${p.reclaim_disk_bytes > 0 ? pill(p.reclaim_disk_human + ' SSD', 'var(--yellow)') : ''}
              </div>
              <div style="font-size:11.5px;color:var(--muted)">${esc(p.description)}</div>
              ${p.command ? `
                <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:6px 9px;background:var(--code-bg);border:1px solid var(--border);border-radius:6px">
                  <code class="mono" style="color:var(--code-text);word-break:break-all">${esc(p.command)}</code>
                  <button type="button" class="btn btn-xs" data-hc-copy="${esc(p.command)}">Copy</button>
                </div>
              ` : ''}
              ${renderEvidenceDetails(p)}
            </div>
          `).join('')}
        </div>
      </div>
    ` : `
      <div class="card cp-active-quiet" style="margin-bottom:12px;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <span style="font-size:12px;color:var(--muted)"><strong style="color:var(--green)">✓</strong> Nhóm 3 · Không phát hiện mục sudo hay thư mục hệ thống phình bất thường</span>
        ${pill('0 lưu ý', 'var(--green)')}
      </div>
    `}

    <!-- Collapsible Policy & Audit History -->
    <details class="cp-history-details">
      <summary class="cp-history-summary">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <strong>Chính sách tự động dọn dẹp &amp; Lịch sử (${history.length})</strong>
          <span class="mono" style="font-size:11px;color:var(--muted)">${pol.auto_enabled ? `Chu kỳ ${pol.interval_hours ?? 6}g` : 'Auto tắt'}${pol.updated_at ? ` · Lưu ${esc(String(pol.updated_at).slice(0, 16).replace('T', ' '))}` : ''}</span>
        </div>
        <span class="cp-history-chevron">▾</span>
      </summary>
      <div class="cp-history-body">
        <div class="grid grid-2" style="align-items:start;margin-bottom:0">
          <div class="card" style="margin-bottom:0">
            <h3 style="margin:0 0 10px">Chính sách Tự động</h3>
            <form id="hc-policy-form" style="display:flex;flex-direction:column;gap:10px;font-size:12px">
              <label style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:7px 9px;background:var(--bg);border:1px solid var(--border);border-radius:6px;cursor:pointer">
                <span><strong>Bật tự động định kỳ</strong> (chỉ Nhóm 1 An toàn 100%)</span>
                <input type="checkbox" id="hc-pol-auto" ${pol.auto_enabled ? 'checked' : ''} style="width:16px;height:16px">
              </label>

              <div class="hc-policy-grid">
                <label for="hc-pol-interval">Chu kỳ tự chạy (giờ, 1–168)</label>
                <input type="number" id="hc-pol-interval" class="input-dark" min="1" max="168" value="${esc(pol.interval_hours ?? 6)}">

                <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
                  <input type="checkbox" id="hc-pol-orphan" ${pol.auto_clean_orphan_verify ? 'checked' : ''}>
                  Server verify mồ côi treo quá (phút)
                </label>
                <input type="number" id="hc-pol-orphan-min" class="input-dark" min="5" max="1440" value="${esc(pol.orphan_verify_min_age_minutes ?? 30)}">

                <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
                  <input type="checkbox" id="hc-pol-orphan-browser" ${pol.auto_clean_orphan_browsers !== false ? 'checked' : ''}>
                  Chrome Preview/Test mồ côi treo quá (phút)
                </label>
                <input type="number" id="hc-pol-orphan-browser-min" class="input-dark" min="5" max="1440" value="${esc(pol.orphan_browser_min_age_minutes ?? 30)}">

                <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
                  <input type="checkbox" id="hc-pol-orphan-test" ${pol.auto_clean_orphan_tests !== false ? 'checked' : ''}>
                  Tiến trình test mồ côi treo quá (phút)
                </label>
                <input type="number" id="hc-pol-orphan-test-min" class="input-dark" min="5" max="1440" value="${esc(pol.orphan_test_min_age_minutes ?? 30)}">

                <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
                  <input type="checkbox" id="hc-pol-agy" ${pol.auto_clean_agy_cli ? 'checked' : ''}>
                  Tỉa <code>antigravity-cli</code> cũ hơn (giờ)
                </label>
                <input type="number" id="hc-pol-agy-hrs" class="input-dark" min="6" max="720" value="${esc(pol.agy_cli_max_age_hours ?? 48)}">

                <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
                  <input type="checkbox" id="hc-pol-idelog" ${pol.auto_clean_ide_oversized_logs ? 'checked' : ''}>
                  Log IDE brain phình ≥ (MB)
                </label>
                <input type="number" id="hc-pol-idelog-mb" class="input-dark" min="10" max="1024" value="${esc(pol.ide_log_min_mb ?? 50)}">

                <label for="hc-pol-scratch-mb" style="padding-left:20px;color:var(--muted)"><code>scratch/</code> cũ &gt; ${esc(pol.ide_scratch_min_age_days ?? 3)} ngày ≥ (MB)</label>
                <input type="number" id="hc-pol-scratch-mb" class="input-dark" min="20" max="2048" value="${esc(pol.ide_scratch_min_mb ?? 100)}">

                <label style="display:flex;align-items:center;gap:6px;cursor:pointer;grid-column:1/-1">
                  <input type="checkbox" id="hc-pol-retention" ${pol.auto_run_factory_retention ? 'checked' : ''}>
                  Tự chạy Factory Layered Retention
                </label>
              </div>

              <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:4px">
                <button type="submit" class="btn btn-sm btn-primary" id="hc-pol-save-btn" ${state.busy ? 'disabled' : ''}>Lưu chính sách</button>
              </div>
            </form>
          </div>

          <div class="card" style="margin-bottom:0">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">
              <h3 style="margin:0">Lịch sử Dọn dẹp (${history.length})</h3>
              <span style="font-size:11px;color:var(--muted)">60 lần gần nhất</span>
            </div>
            <div class="table-wrap" style="max-height:320px;overflow-y:auto">
              <table>
                <thead>
                  <tr><th>Thời gian</th><th>Nguồn</th><th>Đã dọn</th><th>Thu hồi</th></tr>
                </thead>
                <tbody>
                  ${history.map((h) => {
                    const trigBadge = h.trigger === 'auto'
                      ? pill('AUTO', 'var(--cyan)')
                      : pill('MANUAL', 'var(--accent)');
                    const freedStr = [
                      (h.freed_ram_mb || 0) > 0 ? fmtMb(h.freed_ram_mb) + ' RAM' : '',
                      (h.freed_disk_bytes || 0) > 0 ? h.freed_disk_human + ' SSD' : '',
                    ].filter(Boolean).join(' + ') || '0';
                const counts = [];
                if (h.processes_stopped) counts.push(`${h.processes_stopped} proc`);
                if (h.files_removed) counts.push(`${h.files_removed} file`);
                return `
                  <tr>
                    <td class="mono" style="white-space:nowrap">${esc(h.executed_at || '—')}</td>
                    <td>${trigBadge}</td>
                    <td style="font-size:11.5px">${esc((h.proposal_ids || []).join(', '))}${counts.length ? `<div class="mono" style="font-size:10.5px">${esc(counts.join(' · '))}</div>` : ''}</td>
                    <td class="mono" style="color:${h.errors_count ? 'var(--yellow)' : 'var(--green)'};white-space:nowrap">${esc(freedStr)}</td>
                  </tr>
                `;
              }).join('') || '<tr><td colspan="4" style="text-align:center;color:var(--muted);padding:20px">Chưa có lịch sử chạy dọn dẹp nào.</td></tr>'}
            </tbody>
          </table>
        </div>
      </div>
    </div>
      </div>
    </details>
  `;

  bindCleanupEvents(host);
}

function renderLiveBrowsersCard(browsers, summary) {
  if (!browsers.length) {
    return `
      <div class="card cp-active-quiet" id="hc-live-browsers-card" style="margin-bottom:12px;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <span style="font-size:12px;color:var(--muted)"><strong style="color:var(--green)">✓</strong> Chrome / Chromium Live · Không có phiên trình duyệt nào đang chạy nền</span>
        <div style="display:flex;align-items:center;gap:6px">
          ${pill('0 phiên', 'var(--green)')}
          <button type="button" class="btn btn-xs" id="hc-open-chrome-tab-btn">Tab Chrome →</button>
        </div>
      </div>
    `;
  }
  const orphCount = Number(summary.orphan_count || 0);
  const sumColor = orphCount > 0 ? 'var(--yellow)' : 'var(--accent)';
  return `
    <div class="card" id="hc-live-browsers-card" style="margin-bottom:12px">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:10px">
        <div>
          <h3 style="margin:0">🌐 Chrome / Chromium đang chạy (${browsers.length} cụm · ${esc(summary.total_mem_human || fmtMb(summary.total_mem_mb))})</h3>
          <div style="font-size:11.5px;color:var(--muted);margin-top:2px">Theo dõi luồng khởi chạy, chế độ cửa sổ/ẩn và RAM tổng gồm toàn bộ helper processes.</div>
        </div>
        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
          ${orphCount > 0 ? pill(`${orphCount} mồ côi · ${summary.orphan_mem_human || fmtMb(summary.orphan_mem_mb)}`, 'var(--red)') : pill(`${summary.total_procs || 0} proc`, sumColor)}
          <button type="button" class="btn btn-xs" id="hc-open-chrome-tab-btn">Tab Chrome →</button>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Phiên / Profile</th>
              <th>Luồng khởi chạy</th>
              <th>PID (+helpers)</th>
              <th>RAM / CPU</th>
              <th>Thời gian</th>
              <th style="text-align:right">Thao tác</th>
            </tr>
          </thead>
          <tbody>
            ${browsers.map((b) => {
              const catPill = b.category === 'sf_preview_orphan'
                ? pill('PREVIEW MỒ CÔI', 'var(--red)')
                : b.category === 'playwright_test'
                  ? pill(b.is_orphan ? 'TEST MỒ CÔI' : 'TEST', b.is_orphan ? 'var(--red)' : 'var(--purple)')
                  : b.category === 'registered_profile'
                    ? pill('PROFILE', 'var(--accent)')
                    : b.category === 'sf_preview_active'
                      ? pill('PREVIEW LIVE', 'var(--cyan)')
                      : pill('CÁ NHÂN', 'var(--muted)');
              const memColor = b.mem_mb >= 700 ? 'var(--red)' : (b.mem_mb >= 300 ? 'var(--yellow)' : 'var(--text)');
              let actionBtn = '<span class="mono" style="font-size:11px;color:var(--muted)">—</span>';
              if (b.stop_mode === 'sigterm') {
                actionBtn = `<button type="button" class="btn btn-xs" style="border-color:var(--red);color:var(--red)" data-hc-stop-browser-pid="${esc(b.root_pid)}" data-hc-stop-browser-label="${esc(b.profile)} (${esc(b.mem_human)})" ${state.busy ? 'disabled' : ''}>⏹ Dừng</button>`;
              } else if (b.stop_mode === 'profile_close') {
                actionBtn = `<button type="button" class="btn btn-xs" data-hc-close-chrome-profile="${esc(b.profile)}" ${state.busy ? 'disabled' : ''}>⏹ Đóng êm</button>`;
              } else if (b.stop_mode === 'protected') {
                actionBtn = '<span class="mono" style="font-size:11px;color:var(--muted)">🔒 Bảo vệ</span>';
              }
              return `
                <tr style="${b.is_orphan ? 'background:rgba(241,91,88,.05)' : ''}">
                  <td title="${esc(b.user_data_dir || b.cmd || '')}">
                    <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap">
                      <strong>${esc(b.profile)}</strong>
                      ${catPill}
                    </div>
                    <div class="mono" style="font-size:10.5px;color:var(--muted);margin-top:2px">${esc(b.browser)} · ${esc(b.mode)}${b.debug_port ? ` · :${esc(b.debug_port)}` : ''}</div>
                  </td>
                  <td style="font-size:12px;color:${b.is_orphan ? 'var(--yellow)' : 'var(--text)'}" title="${esc(b.cmd || '')}">${esc(b.caller_label || '—')}</td>
                  <td class="mono" style="white-space:nowrap">${esc(b.root_pid)} <span style="color:var(--muted)">(+${esc(b.helper_count || 0)})</span></td>
                  <td class="mono" style="white-space:nowrap"><strong style="color:${memColor}">${esc(b.mem_human)}</strong> <span style="color:var(--muted)">· ${esc(b.cpu)}%</span></td>
                  <td class="mono" style="white-space:nowrap">${esc(b.etime_human || b.etime || '—')}</td>
                  <td style="text-align:right;white-space:nowrap">${actionBtn}</td>
                </tr>
              `;
            }).join('')}
          </tbody>
        </table>
      </div>
    </div>
  `;
}

function renderDryRunBanner(report) {
  const entry = report.entry || {};
  const results = Array.isArray(entry.results) ? entry.results : [];
  return `
    <div class="card" style="margin-bottom:16px;border-color:var(--accent);background:color-mix(in srgb, var(--accent) 6%, var(--bg2))">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:8px">
        <strong style="color:var(--accent)">👁️ Kết quả Dry-Run (Chưa xóa gì)</strong>
        <button type="button" class="btn btn-xs" id="hc-dismiss-dryrun-btn">✕ Đóng</button>
      </div>
      <div style="font-size:12.5px;margin-bottom:6px">
        Ước tính thu hồi: <strong>${esc(fmtMb(entry.freed_ram_mb))} RAM</strong> + <strong>${esc(entry.freed_disk_human || '0 B')} SSD</strong>
      </div>
      <div style="display:flex;flex-direction:column;gap:4px;font-size:11.5px">
        ${results.map((r) => `
          <div class="mono">
            • ${esc(r.id)}: ${r.skipped ? `bỏ qua (${esc(r.reason)})` : `${r.items_removed ?? r.count ?? 0} mục · RAM ${esc(fmtMb(r.freed_ram_mb))} · Disk ${esc(r.freed_disk_human || '0 B')}`}
          </div>
        `).join('')}
      </div>
    </div>
  `;
}

function bindCleanupEvents(host) {
  host.querySelector('#hc-run-safe-all-btn')?.addEventListener('click', () => {
    runCleanup({ mode: 'safe_auto', dryRun: false });
  });
  host.querySelector('#hc-dryrun-safe-btn')?.addEventListener('click', () => {
    runCleanup({ mode: 'safe_auto', dryRun: true });
  });
  host.querySelector('#hc-refresh-btn')?.addEventListener('click', () => {
    refresh(true);
  });
  host.querySelector('#hc-dismiss-dryrun-btn')?.addEventListener('click', () => {
    state.dryRunReport = null;
    renderCleanupPanel();
  });

  host.querySelectorAll('[data-hc-dryrun-id]').forEach((btn) => {
    btn.addEventListener('click', () => {
      runCleanup({ mode: 'selected', proposalIds: [btn.dataset.hcDryrunId], dryRun: true });
    });
  });

  host.querySelectorAll('[data-hc-safe-id]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const sub = btn.dataset.hcSub || '';
      runCleanup({
        mode: 'selected',
        proposalIds: [btn.dataset.hcSafeId],
        dryRun: false,
        subTarget: sub || undefined,
      });
    });
  });

  host.querySelector('#hc-open-chrome-tab-btn')?.addEventListener('click', () => {
    if (typeof window.navigateTo === 'function') {
      window.navigateTo('chrome');
    }
  });

  host.querySelectorAll('[data-hc-stop-browser-pid]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const pid = Number(btn.dataset.hcStopBrowserPid);
      const label = btn.dataset.hcStopBrowserLabel || `PID ${pid}`;
      if (!pid || !window.confirm(`Xác nhận gửi SIGTERM dừng cụm Chrome "${label}"?`)) return;
      state.busy = true;
      renderCleanupPanel();
      try {
        const { ok, data } = await hcApi('/api/chrome-profiles/processes/stop', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ pid }),
        });
        if (ok) {
          notify(`✅ Đã dừng PID ${data.stopped_pid} (${data.profile || ''} · ~${data.freed_ram_human || '0 MB'})`);
          await refresh(true);
        } else {
          notify('❌ ' + (data.error || 'Không dừng được tiến trình Chrome'), 'var(--red)');
        }
      } catch (err) {
        notify('❌ Lỗi dừng tiến trình Chrome: ' + err, 'var(--red)');
      } finally {
        state.busy = false;
        if (state.activeSubTab === 'cleanup') renderCleanupPanel();
      }
    });
  });

  host.querySelectorAll('[data-hc-close-chrome-profile]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const prof = btn.dataset.hcCloseChromeProfile;
      if (!prof || !window.confirm(`Xác nhận đóng êm Chrome profile "${prof}" (giữ nguyên cookie/session)?`)) return;
      state.busy = true;
      renderCleanupPanel();
      try {
        const { ok, data } = await hcApi('/api/chrome-profiles/close', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ profile: prof }),
        });
        if (ok) {
          notify(`✅ Đã đóng êm Chrome profile '${prof}'`);
          await refresh(true);
        } else {
          notify('❌ ' + (data.error || 'Không đóng được Chrome profile'), 'var(--red)');
        }
      } catch (err) {
        notify('❌ Lỗi đóng Chrome profile: ' + err, 'var(--red)');
      } finally {
        state.busy = false;
        if (state.activeSubTab === 'cleanup') renderCleanupPanel();
      }
    });
  });

  host.querySelectorAll('[data-hc-manual-id]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const id = btn.dataset.hcManualId;
      const sub = btn.dataset.hcSub || '';
      const label = btn.dataset.hcLabel || id;
      if (!window.confirm(`Xác nhận thực hiện: ${label}?\n\nHệ thống sẽ gửi tín hiệu thoát êm (không tự chạy ngầm).`)) {
        return;
      }
      runCleanup({
        mode: 'selected',
        proposalIds: [id],
        dryRun: false,
        allowManual: true,
        subTarget: sub || undefined,
      });
    });
  });

  host.querySelectorAll('[data-hc-copy]').forEach((btn) => {
    btn.addEventListener('click', () => copyText(btn.dataset.hcCopy));
  });

  host.querySelector('#hc-policy-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    await savePolicy(host);
  });
}

async function runCleanup({ mode = 'selected', proposalIds = [], dryRun = false, allowManual = false, subTarget = undefined } = {}) {
  state.busy = true;
  renderSubTabs();
  renderStorageQuickStrip();
  if (state.activeSubTab === 'cleanup') renderCleanupPanel();
  try {
    const payload = {
      mode,
      proposal_ids: proposalIds,
      dry_run: dryRun,
      allow_manual: allowManual,
    };
    if (subTarget) payload.sub_target = subTarget;
    const { ok, data } = await hcApi('/api/storage/cleanup/run', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (data && data.scan) {
      state.data = data.scan;
    }
    if (dryRun) {
      state.dryRunReport = data;
      notify('👁️ Đã tạo bản xem trước Dry-Run');
    } else if (ok) {
      state.dryRunReport = null;
      const e = data.entry || {};
      const parts = [];
      if (e.freed_ram_mb > 0) parts.push(`${fmtMb(e.freed_ram_mb)} RAM`);
      if (e.freed_disk_bytes > 0) parts.push(`${e.freed_disk_human} SSD`);
      notify(`✅ Đã dọn xong${parts.length ? ': ' + parts.join(' + ') : ''}!`);
      if (typeof window.loadStorage === 'function' && state.activeSubTab === 'storage') {
        window.loadStorage(false);
      }
    } else {
      notify('❌ Dọn dẹp gặp lỗi: ' + ((data.errors && data.errors[0]) || data.error || 'Unknown'), 'var(--red)');
    }
  } catch (err) {
    notify('❌ Lỗi gọi API cleanup: ' + err, 'var(--red)');
  } finally {
    state.busy = false;
    renderSubTabs();
    renderStorageQuickStrip();
    if (state.activeSubTab === 'cleanup') renderCleanupPanel();
  }
}

async function savePolicy(host) {
  state.busy = true;
  const saveBtn = host.querySelector('#hc-pol-save-btn');
  if (saveBtn) {
    saveBtn.disabled = true;
    saveBtn.textContent = '⏳ Đang lưu...';
  }
  try {
    const body = {
      auto_enabled: Boolean(host.querySelector('#hc-pol-auto')?.checked),
      interval_hours: Number(host.querySelector('#hc-pol-interval')?.value || 6),
      auto_clean_orphan_verify: Boolean(host.querySelector('#hc-pol-orphan')?.checked),
      orphan_verify_min_age_minutes: Number(host.querySelector('#hc-pol-orphan-min')?.value || 30),
      auto_clean_orphan_browsers: Boolean(host.querySelector('#hc-pol-orphan-browser')?.checked),
      orphan_browser_min_age_minutes: Number(host.querySelector('#hc-pol-orphan-browser-min')?.value || 30),
      auto_clean_orphan_tests: Boolean(host.querySelector('#hc-pol-orphan-test')?.checked),
      orphan_test_min_age_minutes: Number(host.querySelector('#hc-pol-orphan-test-min')?.value || 30),
      auto_clean_agy_cli: Boolean(host.querySelector('#hc-pol-agy')?.checked),
      agy_cli_max_age_hours: Number(host.querySelector('#hc-pol-agy-hrs')?.value || 48),
      auto_clean_ide_oversized_logs: Boolean(host.querySelector('#hc-pol-idelog')?.checked),
      ide_log_min_mb: Number(host.querySelector('#hc-pol-idelog-mb')?.value || 50),
      ide_scratch_min_mb: Number(host.querySelector('#hc-pol-scratch-mb')?.value || 100),
      auto_run_factory_retention: Boolean(host.querySelector('#hc-pol-retention')?.checked),
    };
    const { ok, data } = await hcApi('/api/storage/cleanup/policy', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (ok) {
      if (data.scan) state.data = data.scan;
      notify('✅ Đã lưu chính sách Tự động dọn dẹp!');
    } else {
      notify('❌ Không lưu được chính sách: ' + (data.error || 'Unknown'), 'var(--red)');
    }
  } catch (err) {
    notify('❌ Lỗi lưu chính sách: ' + err, 'var(--red)');
  } finally {
    state.busy = false;
    renderSubTabs();
    renderStorageQuickStrip();
    renderCleanupPanel();
  }
}

export function switchSubTab(tabId) {
  state.activeSubTab = tabId === 'cleanup' ? 'cleanup' : 'storage';
  renderSubTabs();
  syncSubTabVisibility();
  if (state.activeSubTab === 'cleanup') {
    if (!state.data && !state.loading) {
      refresh(false);
    } else {
      renderCleanupPanel();
    }
  }
}

export async function refresh(force = false) {
  if (state.loading) return;
  state.loading = true;
  if (state.activeSubTab === 'cleanup' && !state.data) {
    renderCleanupPanel();
  }
  try {
    const url = force ? '/api/storage/cleanup?refresh=1' : '/api/storage/cleanup';
    const { ok, data } = await hcApi(url);
    if (ok) {
      state.data = data;
      renderSubTabs();
      renderStorageQuickStrip();
      if (state.activeSubTab === 'cleanup') {
        renderCleanupPanel();
      }
    }
  } catch (_) {
    // Non-fatal; storage guard remains usable
  } finally {
    state.loading = false;
  }
}

function initHostCleanup() {
  renderSubTabs();
  syncSubTabVisibility();
}

window.sfHostCleanup = {
  refresh,
  switchSubTab,
  syncVisibility: syncSubTabVisibility,
  runCleanup,
};

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initHostCleanup);
} else {
  initHostCleanup();
}
