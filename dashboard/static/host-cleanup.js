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
    : (state.data ? pill('✓ Gọn gàng', 'var(--green)') : '');

  host.innerHTML = `
    <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin:0 0 16px;padding-bottom:10px;border-bottom:1px solid var(--border)" role="tablist" aria-label="Storage and Cleanup tabs">
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
        <button type="button" role="tab" aria-selected="${state.activeSubTab === 'storage' ? 'true' : 'false'}" class="btn btn-sm ${state.activeSubTab === 'storage' ? 'btn-primary' : ''}" data-hc-tab="storage">
          💾 Storage &amp; WD_BLACK Guard
        </button>
        <button type="button" role="tab" aria-selected="${state.activeSubTab === 'cleanup' ? 'true' : 'false'}" class="btn btn-sm ${state.activeSubTab === 'cleanup' ? 'btn-primary' : ''}" data-hc-tab="cleanup">
          🧹 Auto-Cleanup &amp; RAM Advisor
        </button>
        ${badgeHtml}
      </div>
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:11.5px;color:var(--muted)">
        ${ramPct ? `<span>🧠 <strong>${esc(ramPct)}</strong></span>` : ''}
        ${m.swap_used_mb != null ? `<span>· Swap <strong>${esc(fmtMb(m.swap_used_mb))}</strong></span>` : ''}
        ${state.data ? `<span>· ${pol.auto_enabled ? '<span style="color:var(--green)">● Auto-Cleanup BẬT</span>' : '<span style="color:var(--muted)">○ Auto-Cleanup TẮT</span>'}</span>` : ''}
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

  host.style.display = 'flex';
  host.innerHTML = `
    <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;min-width:0">
      <span class="live-dot" style="background:${statusColor};box-shadow:0 0 6px ${statusColor};margin-right:0"></span>
      <strong style="color:var(--text)">🧠 RAM ${m.memory_free_pct != null ? m.memory_free_pct + '% free' : fmtMb(m.available_mb) + ' avail'}</strong>
      <span>· Trống trực tiếp <strong>${esc(fmtMb(m.free_mb))}</strong> · Nén <strong>${esc(fmtMb(m.compressor_mb))}</strong> · Swap <strong>${esc(fmtMb(m.swap_used_mb))}</strong></span>
      <span>· ${totalCount > 0 ? `<strong style="color:var(--yellow)">${totalCount} đề xuất dọn dẹp</strong>` : '<span style="color:var(--green)">Không có rác cần dọn</span>'}</span>
      <span>· Auto: <strong>${pol.auto_enabled ? `mỗi ${pol.interval_hours}g` : 'Tắt'}</strong></span>
    </div>
    <div style="display:flex;gap:6px;flex-wrap:wrap;flex-shrink:0">
      ${safeCount > 0 ? `<button type="button" class="btn btn-xs btn-primary" id="hc-strip-safe-btn" ${state.busy ? 'disabled' : ''}>🧹 Dọn ngay (${safeCount} mục an toàn)</button>` : ''}
      <button type="button" class="btn btn-xs" id="hc-strip-open-btn">Mở Cleanup &amp; RAM Advisor →</button>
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
          <button type="button" class="btn btn-sm btn-primary" id="hc-run-safe-all-btn" ${state.busy ? 'disabled' : ''}>🧹 Dọn ngay An toàn 100%</button>
          <button type="button" class="btn btn-sm" id="hc-dryrun-safe-btn" ${state.busy ? 'disabled' : ''}>👁️ Dry-Run</button>
          <button type="button" class="btn btn-sm" id="hc-refresh-btn" ${state.busy ? 'disabled' : ''}>↻ Quét lại</button>
        </div>
      </div>
    </div>

    ${state.dryRunReport ? renderDryRunBanner(state.dryRunReport) : ''}

    <!-- Section 1: Safe Auto 100% -->
    <div class="card" style="margin-bottom:16px">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:12px">
        <div>
          <h3 style="margin:0;color:var(--green)">🛡️ Nhóm 1 · An toàn 100% (Tự động định kỳ &amp; Dọn 1-Click)</h3>
          <div style="font-size:12px;color:var(--muted);margin-top:3px">Chỉ xử lý server verify mồ côi (<code>PPID=1</code>), lịch sử <code>agy</code> CLI tự động cũ, log/scratch tạm phình to và Factory retention. Không bao giờ chạm vào tiến trình production hay phiên đang chạy.</div>
        </div>
      </div>
      <div style="display:flex;flex-direction:column;gap:10px">
        ${safeProps.map((p) => {
          const reclaim = [
            p.reclaim_ram_mb > 0 ? fmtMb(p.reclaim_ram_mb) + ' RAM' : '',
            p.reclaim_disk_bytes > 0 ? p.reclaim_disk_human + ' SSD' : '',
          ].filter(Boolean).join(' + ');
          return `
            <div style="padding:12px 14px;border:1px solid ${p.actionable ? 'color-mix(in srgb, var(--green) 42%, var(--border))' : 'var(--border)'};border-radius:8px;background:var(--bg)">
              <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;flex-wrap:wrap">
                <div style="min-width:0;flex:1">
                  <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                    <strong style="font-size:13.5px">${esc(p.title)}</strong>
                    ${p.actionable ? pill(reclaim || `${p.count} mục`, 'var(--yellow)') : pill('✓ Sạch', 'var(--green)')}
                    ${p.auto_enabled ? pill('Auto: BẬT', 'var(--green)') : pill('Auto: TẮT', 'var(--muted)')}
                  </div>
                  <div style="font-size:12px;color:var(--text);margin-top:4px">${esc(p.description)}</div>
                  <div style="font-size:11px;color:var(--muted);margin-top:3px">${esc(p.impact)}</div>
                </div>
                <div style="display:flex;gap:6px;flex-shrink:0">
                  <button type="button" class="btn btn-xs" data-hc-dryrun-id="${esc(p.id)}" ${state.busy ? 'disabled' : ''}>👁️ Dry-Run</button>
                  <button type="button" class="btn btn-xs ${p.actionable ? 'btn-primary' : ''}" data-hc-safe-id="${esc(p.id)}" ${state.busy || !p.actionable ? 'disabled' : ''}>🧹 Dọn ngay</button>
                </div>
              </div>
              ${renderEvidenceDetails(p)}
            </div>
          `;
        }).join('')}
      </div>
    </div>

    <!-- Section 2: Manual Confirm Proposals -->
    <div class="card" style="margin-bottom:16px">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:12px">
        <div>
          <h3 style="margin:0;color:var(--yellow)">⚠️ Nhóm 2 · Đề xuất cần bạn duyệt (App Desktop, Dev Server, Trình duyệt)</h3>
          <div style="font-size:12px;color:var(--muted);margin-top:3px">Hệ thống <strong>không bao giờ tự tắt ngầm</strong> nhóm này — chỉ thực thi khi bạn bấm nút và xác nhận.</div>
        </div>
        ${pill(`${manualProps.length} đề xuất`, manualProps.length ? 'var(--yellow)' : 'var(--green)')}
      </div>
      ${manualProps.length ? `
        <div style="display:flex;flex-direction:column;gap:10px">
          ${manualProps.map((p) => `
            <div style="padding:12px 14px;border:1px solid color-mix(in srgb, var(--yellow) 40%, var(--border));border-radius:8px;background:var(--bg)">
              <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;flex-wrap:wrap">
                <div style="min-width:0;flex:1">
                  <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                    <strong style="font-size:13.5px">${esc(p.title)}</strong>
                    ${p.reclaim_ram_mb > 0 ? pill('~' + fmtMb(p.reclaim_ram_mb) + ' RAM', 'var(--yellow)') : ''}
                  </div>
                  <div style="font-size:12px;color:var(--text);margin-top:4px">${esc(p.description)}</div>
                  <div style="font-size:11px;color:var(--muted);margin-top:3px">${esc(p.impact)}</div>
                </div>
                <div style="display:flex;gap:6px;flex-shrink:0">
                  <button type="button" class="btn btn-xs" data-hc-manual-id="${esc(p.id)}" data-hc-sub="" data-hc-label="${esc(p.title)} (~${esc(fmtMb(p.reclaim_ram_mb))})" ${state.busy ? 'disabled' : ''}>
                    ⏹ Dọn cả nhóm
                  </button>
                </div>
              </div>
              ${renderEvidenceDetails(p)}
            </div>
          `).join('')}
        </div>
      ` : `
        <div style="padding:14px;text-align:center;color:var(--green);font-size:12.5px;border:1px dashed var(--border);border-radius:8px">
          ✓ Không phát hiện Docker rỗng, app nhàn rỗi hay dev server treo nào cần đóng.
        </div>
      `}
    </div>

    <!-- Section 3: Guided Sudo & Advisory -->
    <div class="card" style="margin-bottom:16px">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:12px">
        <div>
          <h3 style="margin:0;color:var(--cyan)">🔐 Nhóm 3 · Hướng dẫn Terminal (Quyền sudo &amp; Hệ thống)</h3>
          <div style="font-size:12px;color:var(--muted);margin-top:3px">Các mục liên quan tới tài khoản macOS khác, daemon hệ thống (<code>coreaudiod</code>) hoặc ổ nội bộ — chỉ hiển thị chẩn đoán và lệnh copy sẵn để bạn chủ động chạy trong Terminal.</div>
        </div>
        ${pill(`${guidedProps.length} lưu ý`, guidedProps.length ? 'var(--cyan)' : 'var(--green)')}
      </div>
      ${guidedProps.length ? `
        <div style="display:flex;flex-direction:column;gap:10px">
          ${guidedProps.map((p) => `
            <div style="padding:12px 14px;border:1px solid color-mix(in srgb, var(--cyan) 38%, var(--border));border-radius:8px;background:var(--bg)">
              <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;flex-wrap:wrap">
                <div style="min-width:0;flex:1">
                  <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                    <strong style="font-size:13.5px">${esc(p.title)}</strong>
                    ${p.reclaim_ram_mb > 0 ? pill('~' + fmtMb(p.reclaim_ram_mb) + ' RAM', 'var(--cyan)') : ''}
                    ${p.reclaim_disk_bytes > 0 ? pill(p.reclaim_disk_human + ' SSD', 'var(--yellow)') : ''}
                  </div>
                  <div style="font-size:12px;color:var(--text);margin-top:4px">${esc(p.description)}</div>
                  <div style="font-size:11px;color:var(--muted);margin-top:3px">${esc(p.impact)}</div>
                </div>
              </div>
              ${p.command ? `
                <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-top:8px;padding:7px 10px;background:var(--code-bg);border:1px solid var(--border);border-radius:6px">
                  <code class="mono" style="color:var(--code-text);word-break:break-all">${esc(p.command)}</code>
                  <button type="button" class="btn btn-xs" data-hc-copy="${esc(p.command)}">📋 Copy lệnh</button>
                </div>
              ` : ''}
              ${renderEvidenceDetails(p)}
            </div>
          `).join('')}
        </div>
      ` : `
        <div style="padding:14px;text-align:center;color:var(--green);font-size:12.5px;border:1px dashed var(--border);border-radius:8px">
          ✓ Không phát hiện phiên user phụ chạy ngầm, lỗi rò rỉ <code>coreaudiod</code> hay thư mục phình bất thường trên SSD nội bộ.
        </div>
      `}
    </div>

    <!-- Bottom 2-col: Policy Editor + Audit History -->
    <div class="grid grid-2" style="align-items:start">
      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:12px">
          <h3 style="margin:0">⚙️ Chính sách Tự động dọn dẹp</h3>
          ${pol.updated_at ? `<span class="mono" style="font-size:10.5px">Lưu: ${esc(String(pol.updated_at).slice(0, 16).replace('T', ' '))}</span>` : ''}
        </div>
        <form id="hc-policy-form" style="display:flex;flex-direction:column;gap:10px;font-size:12.5px">
          <label style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:8px 10px;background:var(--bg);border:1px solid var(--border);border-radius:6px;cursor:pointer">
            <span><strong>Bật Tự động dọn dẹp định kỳ</strong><br><span style="font-size:11px;color:var(--muted)">Chạy nền trong ControlPlaneMaintenance (chỉ chạy Nhóm 1 An toàn 100%)</span></span>
            <input type="checkbox" id="hc-pol-auto" ${pol.auto_enabled ? 'checked' : ''} style="width:16px;height:16px">
          </label>

          <div style="display:grid;grid-template-columns:1fr 110px;gap:8px;align-items:center">
            <label for="hc-pol-interval">Chu kỳ tự chạy (giờ, 1–168)</label>
            <input type="number" id="hc-pol-interval" class="input-dark" min="1" max="168" value="${esc(pol.interval_hours ?? 6)}">

            <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
              <input type="checkbox" id="hc-pol-orphan" ${pol.auto_clean_orphan_verify ? 'checked' : ''}>
              Dọn server verify mồ côi nếu treo quá (phút)
            </label>
            <input type="number" id="hc-pol-orphan-min" class="input-dark" min="5" max="1440" value="${esc(pol.orphan_verify_min_age_minutes ?? 30)}">

            <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
              <input type="checkbox" id="hc-pol-agy" ${pol.auto_clean_agy_cli ? 'checked' : ''}>
              Tỉa <code>antigravity-cli</code> cũ hơn (giờ)
            </label>
            <input type="number" id="hc-pol-agy-hrs" class="input-dark" min="6" max="720" value="${esc(pol.agy_cli_max_age_hours ?? 48)}">

            <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
              <input type="checkbox" id="hc-pol-idelog" ${pol.auto_clean_ide_oversized_logs ? 'checked' : ''}>
              Dọn log IDE brain phình ≥ (MB, cũ &gt; 24g)
            </label>
            <input type="number" id="hc-pol-idelog-mb" class="input-dark" min="10" max="1024" value="${esc(pol.ide_log_min_mb ?? 50)}">

            <label for="hc-pol-scratch-mb" style="padding-left:20px;color:var(--muted)">Dọn <code>scratch/</code> cũ &gt; ${esc(pol.ide_scratch_min_age_days ?? 3)} ngày ≥ (MB)</label>
            <input type="number" id="hc-pol-scratch-mb" class="input-dark" min="20" max="2048" value="${esc(pol.ide_scratch_min_mb ?? 100)}">

            <label style="display:flex;align-items:center;gap:6px;cursor:pointer;grid-column:1/-1">
              <input type="checkbox" id="hc-pol-retention" ${pol.auto_run_factory_retention ? 'checked' : ''}>
              Tự chạy Factory Layered Retention (sf-runs logs, snapshots, worktrees)
            </label>
          </div>

          <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:4px">
            <button type="submit" class="btn btn-sm btn-primary" id="hc-pol-save-btn" ${state.busy ? 'disabled' : ''}>💾 Lưu chính sách</button>
          </div>
        </form>
      </div>

      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">
          <h3 style="margin:0">📜 Lịch sử Dọn dẹp (${history.length})</h3>
          <span style="font-size:11px;color:var(--muted)">60 lần gần nhất trên WD_BLACK</span>
        </div>
        <div class="table-wrap" style="max-height:360px;overflow-y:auto">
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
  `;

  bindCleanupEvents(host);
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
      runCleanup({ mode: 'selected', proposalIds: [btn.dataset.hcSafeId], dryRun: false });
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
