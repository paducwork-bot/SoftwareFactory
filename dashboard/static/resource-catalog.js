// Resource Catalog, Detail, Comparison, Trial Protocol & Rating UI.
// Extracted from dashboard/index.html so all catalog/provenance rendering is
// directly unit-testable and cleanly aligned with scripts/resource_scoring.py.
(function initResourceCatalog(global) {
  'use strict';

  const TYPE_ICONS = {
    'agent-skill': '🤖',
    blueprint: '🏛️',
    framework: '🏗️',
    tool: '🔧',
    service: '☁️',
    template: '📋',
    reference: '📖',
  };
  const VERDICT_ICONS = {
    essential: '⭐',
    effective: '✅',
    partial: '🔶',
    ineffective: '❌',
    replaced: '🔄',
    not_tested: '⏳',
  };
  const AUTO_LABELS = {
    stars: 'GitHub Stars',
    downloads: 'npm Downloads/wk',
    freshness: 'Freshness (Last Commit)',
    issues_health: 'Issue Ratio Health',
    contributors: 'Contributors',
    typescript: 'Language / Typing',
    license: 'License',
    release_frequency: 'Release Frequency',
  };
  const AE_LABELS = {
    usage_spread: 'Projects Spread',
    import_depth: 'Usage / Import Depth',
    longevity: 'Git Longevity',
    stability: 'Stability (No Churn/Fixes)',
    build_health: 'Project Build Health',
    production_role: 'Production Role',
  };

  const state = {
    data: null,
    catalogPool: [],
    filter: 'all',
    searchQ: '',
    sort: 'score',
    includeBaseline: false,
    compareList: [],
    searchTimer: null,
    lastDetail: null,
  };

  function esc(s) {
    if (typeof global.escapeHtml === 'function') return global.escapeHtml(s);
    return String(s ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function safeHref(u) {
    if (typeof global.safeHref === 'function') return global.safeHref(u);
    const s = String(u || '').trim();
    return /^https?:\/\//i.test(s) ? s : '#';
  }

  function fmtNum(n) {
    if (typeof global.fmtNum === 'function') return global.fmtNum(n);
    if (n == null || Number.isNaN(Number(n))) return '—';
    const v = Number(n);
    if (v >= 1_000_000) return (v / 1_000_000).toFixed(1) + 'M';
    if (v >= 1_000) return (v / 1_000).toFixed(1) + 'K';
    return String(v);
  }

  function scoreColor(val) {
    if (typeof global.scoreColor === 'function') return global.scoreColor(val);
    if (val == null) return 'var(--muted)';
    const n = Number(val);
    return n >= 8 ? 'var(--green)' : n >= 6 ? 'var(--cyan)' : n >= 4 ? 'var(--yellow)' : 'var(--red)';
  }

  function showToast(msg, color) {
    if (typeof global.toast === 'function') global.toast(msg, color);
  }

  async function callApi(url, opts = {}) {
    if (typeof global.api === 'function') return global.api(url, opts);
    const headers = { 'X-SF-Requested-With': 'SoftwareFactory', ...((opts && opts.headers) || {}) };
    const r = await global.fetch(url, { ...opts, headers });
    if (r.status === 401 && global.location) {
      global.location.href = '/login';
      throw new Error('Unauthorized');
    }
    const text = await r.text();
    try {
      return text ? JSON.parse(text) : { ok: r.ok, status: r.status };
    } catch (_) {
      return { ok: false, error: text || 'HTTP ' + r.status, status: r.status };
    }
  }

  function setResData(data) {
    state.data = data || null;
    if (!state.searchQ && data && Array.isArray(data.resources)) {
      state.catalogPool = data.resources.slice();
    }
    global.resData = state.data;
  }

  // ── Score & Provenance Helpers (aligned with scripts/resource_scoring.py) ──
  function getScore(r) {
    const auto = r && r.auto_metrics && r.auto_metrics.auto_score;
    const ae = r && r.auto_experience && r.auto_experience.experience_score;
    const exp = r && r.experience && r.experience.experience_score;
    const hasExp = ae != null || exp != null;
    const basis =
      (r && r.evidence && r.evidence.score_basis) ||
      (auto != null && hasExp
        ? 'combined_evidence'
        : hasExp
          ? 'experience_evidence'
          : auto != null
            ? 'ecosystem_only'
            : 'unscored');
    if (basis === 'combined_evidence') {
      const val = r.combined_score != null ? r.combined_score : ae != null ? ae : exp != null ? exp : auto;
      return { val, label: 'Tổng hợp', icon: '🎯', autoOnly: false, basis };
    }
    if (basis === 'experience_evidence') {
      const val = r.combined_score != null ? r.combined_score : ae != null ? ae : exp;
      return {
        val,
        label: exp != null && ae == null ? 'Trải nghiệm thủ công' : 'Trải nghiệm scanner',
        icon: '🔬',
        autoOnly: false,
        basis,
      };
    }
    if (basis === 'ecosystem_only') {
      return { val: auto, label: 'Hệ sinh thái', icon: '⚡', autoOnly: true, basis };
    }
    return { val: null, label: 'Chưa chấm', icon: '—', autoOnly: false, basis: 'unscored' };
  }

  function formatScoreBreakdown(r) {
    const sc = getScore(r);
    const auto = r && r.auto_metrics && r.auto_metrics.auto_score;
    const ae = r && r.auto_experience && r.auto_experience.experience_score;
    const man = r && r.experience && r.experience.experience_score;
    if (sc.basis === 'ecosystem_only') return `Hệ sinh thái · Auto ${auto}`;
    if (sc.basis === 'unscored') return 'Chưa chấm';
    const parts = [];
    if (auto != null) parts.push(`Auto ${auto}`);
    if (ae != null) parts.push(`Scanner ${ae}`);
    if (man != null) parts.push(`Thủ công ${man}`);
    return parts.join(' · ') || sc.label;
  }

  function usageStatusLabel(status) {
    return (
      {
        observed: 'Đã thấy dùng qua scanner (dependency/import/skill)',
        recorded_evidence: 'Có ghi nhận sử dụng / đánh giá thủ công',
        inferred_fit: 'Chỉ có Fit suy luận từ README/metadata',
        catalog_only: 'Catalog — chưa có bằng chứng dùng',
      }[status] || 'Chưa phân loại bằng chứng dùng'
    );
  }

  function usageStatusShort(status) {
    return (
      {
        observed: 'Scanner',
        recorded_evidence: 'Ghi nhận',
        inferred_fit: 'Fit suy luận',
        catalog_only: 'Catalog',
      }[status] || '—'
    );
  }

  function scoreBasisMeta(basis) {
    return (
      {
        combined_evidence: { label: 'Điểm tổng hợp (Hệ sinh thái + Trải nghiệm)', tone: 'is-ok' },
        experience_evidence: { label: 'Điểm trải nghiệm', tone: 'is-cyan' },
        ecosystem_only: { label: 'Chỉ điểm hệ sinh thái (Ecosystem only)', tone: 'is-warn' },
        unscored: { label: 'Chưa có điểm', tone: 'is-warn' },
      }[basis] || { label: 'Chưa rõ cơ sở điểm', tone: 'is-warn' }
    );
  }

  function benchmarkStatusLabel(bm) {
    if (!bm) return 'Chưa chạy task benchmark';
    if (bm.status === 'winner') return `Đã thắng ${bm.wins} task benchmark xác minh`;
    if (bm.status === 'compared') return `Đã so sánh ${bm.runs} task benchmark xác minh`;
    if (bm.status === 'recorded_unverified') {
      return `Trial đã ghi (${bm.unverified_runs || 1}) nhưng thiếu duration_ms xác minh`;
    }
    return 'Chưa chạy task benchmark';
  }

  function verdictBadgeClass(v) {
    if (v === 'essential' || v === 'effective') return 'badge-active';
    if (
      v === 'partial' ||
      v === 'license_review' ||
      v === 'needs_benchmark' ||
      v === 'incomplete' ||
      v === 'review_changed' ||
      v === 'review_expired'
    ) {
      return 'badge-paused';
    }
    if (v === 'ineffective' || v === 'safety_failed' || v === 'blocked' || v === 'archived') return 'badge-danger';
    return 'badge-archived';
  }

  // ── Catalog Load & Controls ───────────────────────────────
  async function loadResources() {
    const q = state.searchQ ? '&q=' + encodeURIComponent(state.searchQ) : '';
    const bl = state.includeBaseline ? '&include_baseline=1' : '&include_baseline=0';
    const data = await callApi('/api/resources?significant=all&sort=' + encodeURIComponent(state.sort) + bl + q);
    setResData(data);
    const navBadge = document.getElementById('nav-res-count');
    if (navBadge && data && data.meta) {
      navBadge.textContent = data.meta.high_leverage_count != null ? data.meta.high_leverage_count : data.meta.total;
    }
    renderResources();
    if (global.sfResourceIntel && typeof global.sfResourceIntel.refresh === 'function') {
      await global.sfResourceIntel.refresh();
    }
  }

  function toggleIncludeBaseline() {
    state.includeBaseline = !state.includeBaseline;
    state.filter = 'all';
    loadResources();
  }

  async function toggleResourceTier(id, nextTier) {
    const data = await callApi('/api/resources/tier', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id, leverage_tier: nextTier }),
    });
    if (data.ok) {
      showToast(nextTier === 'baseline' ? '🧱 Đã ẩn vào nhóm stack căn bản' : '💎 Đã đưa lên nhóm High-Leverage Gems');
      await loadResources();
      const det = document.getElementById('res-detail');
      if (det && det.style.display !== 'none') {
        if (nextTier === 'baseline' && !state.includeBaseline) setResViewMode('list');
        else showResDetail(id);
      }
    } else {
      showToast('❌ ' + (data.error || 'Failed'), 'var(--red)');
    }
  }

  function onSearchInput(val) {
    state.searchQ = val;
    clearTimeout(state.searchTimer);
    state.searchTimer = setTimeout(loadResources, 180);
  }

  function onSortChange(val) {
    state.sort = val;
    loadResources();
  }

  async function triggerRescan() {
    const btn = document.getElementById('rescan-btn');
    const orig = btn ? btn.textContent : '';
    if (btn) {
      btn.disabled = true;
      btn.textContent = 'Đang quét...';
    }
    try {
      const result = await callApi('/api/resources/rescan', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ mode: 'full' }),
      });
      if (result.ok) {
        const si = result.scan_info || {};
        showToast(`Quét xong ${si.projects_scanned || 0} dự án · ${si.deps_found || 0} tài nguyên`);
        await loadResources();
      } else {
        showToast('Quét lỗi: ' + (result.error || ''), 'var(--red)');
      }
    } catch (e) {
      showToast('Lỗi: ' + e, 'var(--red)');
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = orig;
      }
    }
  }

  async function triggerEnrich(singleId = '') {
    const btn = singleId ? document.getElementById('detail-enrich-btn') : document.getElementById('enrich-btn');
    const origText = btn ? btn.textContent : '';
    if (btn) {
      btn.disabled = true;
      btn.textContent = 'Đang làm mới...';
    }
    try {
      const result = await callApi('/api/resources/enrich', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(singleId ? { id: singleId } : { all: true }),
      });
      if (result.ok) {
        showToast(singleId ? `Đã cập nhật GitHub/npm cho ${singleId}` : 'Đã cập nhật toàn bộ GitHub/npm/CVE');
        await loadResources();
        if (singleId) showResDetail(singleId);
      } else {
        showToast('Làm mới lỗi: ' + (result.error || ''), 'var(--red)');
      }
    } catch (e) {
      showToast('Lỗi: ' + e, 'var(--red)');
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = origText;
      }
    }
  }

  function renderResources() {
    if (!state.data) return;
    const m = state.data.meta || {};
    const r = state.data.resources || [];
    const w = m.watcher || {};
    const scan = m.last_scan || {};

    const driftIntH = w.auto_enrich_interval_hours || 6;
    const fullEnr = m.last_full_enriched || m.last_enriched || '—';
    const syncedOpen = Number(w.synced_findings_open || 0);
    const autoSelTotal = Number((m.auto_selections && m.auto_selections.total_count) || 0);
    const aiIndexPath = m.ai_index_md_path || '/Volumes/WD_BLACK/System/SoftwareFactory/runtime-docs/AI_TOOLING_INDEX.md';
    const provView = (m.provenance && m.provenance.view) || {};
    const observedInView = Number(provView.observed ?? m.observed_usage_in_pool ?? 0);
    const recordedInView = Number(provView.recorded_evidence ?? m.evidence_in_pool ?? 0);
    const noUsageInView = Number(
      provView.no_usage_evidence ?? m.no_usage_in_pool ?? Math.max(0, Number(m.filtered || 0) - observedInView - recordedInView)
    );
    const benchInView = Number(provView.benchmarked ?? m.benchmarked_in_pool ?? 0);
    const unverifiedInView = Number(provView.unverified_trials ?? m.unverified_trials_in_pool ?? 0);
    const benchTitle =
      unverifiedInView > 0
        ? `Số tài nguyên có task trial hợp lệ trong danh sách hiện tại (ngoài ra còn ${unverifiedInView} trial đã ghi nhưng thiếu duration_ms xác minh)`
        : 'Số tài nguyên có kết quả head-to-head task trial hợp lệ trong danh sách hiện tại';
    const watchBar = document.getElementById('res-watcher-bar');
    if (watchBar) {
      watchBar.innerHTML = `
      <div class="ri-autopilot-left">
        <span class="live-dot" style="background:${w.running ? 'var(--green)' : 'var(--yellow)'}"></span>
        <strong>Auto-Pilot 24/7</strong>
        <span class="ri-dot-sep">·</span>
        <span>Scan ${w.interval_seconds || 60}s</span>
        <span class="ri-dot-sep">·</span>
        <span>Stars &amp; Radar 6h</span>
        <span class="ri-dot-sep">·</span>
        <span>Enrich ${driftIntH}h</span>
        <span class="ri-dot-sep">·</span>
        <span>Scout 24h</span>
        <span class="kz-pill is-cyan" title="AI tự động chọn resource/blueprint theo ngữ cảnh trong mọi luồng và file ${esc(aiIndexPath)}">AI Auto-Select${autoSelTotal > 0 ? ` · ${autoSelTotal}` : ''}</span>
        ${syncedOpen > 0 ? `<span class="kz-pill is-warn" title="Drift/CVE đã đồng bộ sang Control Plane Findings">${syncedOpen} drift alerts</span>` : ''}
      </div>
      <div class="ri-autopilot-right mono">
        <span title="Đang hiển thị ${m.filtered}/${m.total} tài nguyên (${state.includeBaseline ? 'gồm cả Stack căn bản' : 'đang ẩn Stack căn bản'})">Catalog ${m.filtered}/${m.total}</span>
        <span class="ri-dot-sep">·</span>
        <span title="Tài nguyên đã có chỉ số hệ sinh thái GitHub/npm/PyPI trên toàn registry">Enriched ${m.has_auto_score || 0}/${m.total}</span>
        <span class="ri-dot-sep">·</span>
        <span title="Số project được scanner quét trong lần scan gần nhất">Quét ${scan.projects_scanned || m.scan_target_count || 0} projects</span>
        <span class="ri-dot-sep">·</span>
        <span title="Đã có dấu vết dependency/import/skill trong project scan (thuộc danh sách hiện tại)">Scanner ${observedInView}</span>
        <span class="ri-dot-sep">·</span>
        <span title="Chưa thấy trong scanner gần nhất nhưng có usage record hoặc đánh giá thủ công">Ghi nhận ${recordedInView}</span>
        <span class="ri-dot-sep">·</span>
        <span title="Chưa có dấu vết scanner hay ghi nhận sử dụng (chỉ là Fit suy luận hoặc Catalog)">Chưa dùng ${noUsageInView}</span>
        <span class="ri-dot-sep">·</span>
        <span title="${esc(benchTitle)}">Benchmark ${benchInView}</span>
        <span class="ri-dot-sep">·</span>
        <span>Cập nhật ${esc(fullEnr)}</span>
      </div>
    `;
    }

    const runCnt = r.filter((x) => x.type !== 'reference' && x.type !== 'blueprint').length;
    const refCnt = r.filter((x) => x.type === 'reference').length;
    const bpTypeCnt = r.filter((x) => x.type === 'blueprint').length;
    const blCnt = m.baseline_count || 0;
    const observedCnt = r.filter((res) => (res.evidence || {}).usage_status === 'observed').length;
    const recordedCnt = r.filter((res) => (res.evidence || {}).usage_status === 'recorded_evidence').length;
    const noUsageCnt = r.filter((res) =>
      ['inferred_fit', 'catalog_only'].includes((res.evidence || {}).usage_status || 'catalog_only')
    ).length;
    const typeEntries = Object.entries(m.types || {}).sort((a, b) => b[1] - a[1]);
    const verdictEntries = Object.entries(m.verdicts || {})
      .filter(([, c]) => c > 0)
      .sort((a, b) => b[1] - a[1]);
    const scopeLabel = state.includeBaseline ? 'Tất cả' : 'High-Leverage';
    let fh = `<button type="button" class="kz-filter-chip ${state.filter === 'all' ? 'is-active' : ''}" data-sf-action="filter-res" data-filter="all" title="${state.includeBaseline ? 'Toàn bộ catalog' : 'Đang ẩn Stack căn bản'}">${scopeLabel} <span class="mono">${r.length}</span></button>`;
    fh += `<button type="button" class="kz-filter-chip ${state.filter === 'role:runnable' ? 'is-active' : ''}" data-sf-action="filter-res" data-filter="role:runnable">Tools &amp; Skills <span class="mono">${runCnt}</span></button>`;
    fh += `<button type="button" class="kz-filter-chip ${state.filter === 'role:reference' ? 'is-active' : ''}" data-sf-action="filter-res" data-filter="role:reference">Knowledge Refs <span class="mono">${refCnt}</span></button>`;
    if (bpTypeCnt > 0) {
      fh += `<button type="button" class="kz-filter-chip ${state.filter === 'role:blueprint' ? 'is-active' : ''}" data-sf-action="filter-res" data-filter="role:blueprint">Blueprints <span class="mono">${bpTypeCnt}</span></button>`;
    }
    fh += `<button type="button" class="kz-filter-chip ${state.filter === 'usage:observed' ? 'is-active' : ''}" data-sf-action="filter-res" data-filter="usage:observed" title="Đã có dấu vết dependency/import/skill trong project scan">Scanner <span class="mono">${observedCnt}</span></button>`;
    if (recordedCnt > 0) {
      fh += `<button type="button" class="kz-filter-chip ${state.filter === 'usage:recorded' ? 'is-active' : ''}" data-sf-action="filter-res" data-filter="usage:recorded" title="Chưa thấy trong scanner gần nhất nhưng có usage record hoặc đánh giá thủ công">Ghi nhận <span class="mono">${recordedCnt}</span></button>`;
    }
    fh += `<button type="button" class="kz-filter-chip ${state.filter === 'usage:no_usage' ? 'is-active' : ''}" data-sf-action="filter-res" data-filter="usage:no_usage" title="Chưa có dấu vết scanner hay ghi nhận sử dụng (gồm Fit suy luận và Catalog)">Chưa dùng <span class="mono">${noUsageCnt}</span></button>`;
    if (blCnt > 0) {
      fh += `<button type="button" class="kz-filter-chip ${state.includeBaseline ? 'is-active' : ''}" onclick="toggleIncludeBaseline()" title="Hiện hoặc ẩn các thư viện stack căn bản">Stack căn bản <span class="mono">${blCnt}</span></button>`;
    }
    fh += `<select class="input-dark ri-mini-select" aria-label="Lọc theo loại" onchange="filterRes(this.value||'all')">
    <option value="">Loại: Tất cả</option>
    ${typeEntries.map(([t, c]) => `<option value="${esc(t)}" ${state.filter === t ? 'selected' : ''}>${esc(t)} (${c})</option>`).join('')}
  </select>`;
    fh += `<select class="input-dark ri-mini-select" aria-label="Lọc theo đánh giá" onchange="filterRes(this.value||'all')">
    <option value="">Verdict: Tất cả</option>
    ${verdictEntries.map(([v, c]) => `<option value="${esc(v)}" ${state.filter === v ? 'selected' : ''}>${esc(v)} (${c})</option>`).join('')}
  </select>`;
    if (state.filter !== 'all') {
      fh += `<button type="button" class="btn btn-xs" data-sf-action="filter-res" data-filter="all">Bỏ lọc</button>`;
    }
    const filtersEl = document.getElementById('res-filters');
    if (filtersEl) filtersEl.innerHTML = fh;

    const filtered =
      state.filter === 'all'
        ? r
        : state.filter === 'role:runnable'
          ? r.filter((res) => res.type !== 'reference' && res.type !== 'blueprint')
          : state.filter === 'role:reference'
            ? r.filter((res) => res.type === 'reference')
            : state.filter === 'role:blueprint'
              ? r.filter((res) => res.type === 'blueprint')
              : state.filter === 'usage:observed'
                ? r.filter((res) => (res.evidence || {}).usage_status === 'observed')
                : state.filter === 'usage:recorded'
                  ? r.filter((res) => (res.evidence || {}).usage_status === 'recorded_evidence')
                  : state.filter === 'usage:no_usage'
                    ? r.filter((res) =>
                        ['inferred_fit', 'catalog_only'].includes((res.evidence || {}).usage_status || 'catalog_only')
                      )
                    : state.filter === 'usage:unobserved'
                      ? r.filter((res) => (res.evidence || {}).usage_status !== 'observed')
                      : r.filter((res) => res.type === state.filter || res.verdict === state.filter);

    const listEl = document.getElementById('res-list');
    if (!listEl) return;
    listEl.innerHTML = `<div class="card ri-table-card"><div class="table-wrap"><table class="ri-table"><thead><tr>
    <th>Tài nguyên</th>
    <th style="width:128px">Loại</th>
    <th style="width:140px;text-align:right">Điểm</th>
    <th style="width:190px">Dự án</th>
    <th style="width:126px;text-align:right">Đánh giá</th>
  </tr></thead><tbody>${
    filtered
      .map((res) => {
        const sc = getScore(res);
        const amData = (res.auto_metrics && res.auto_metrics.data) || {};
        const ae = res.auto_experience || {};
        const evidence = res.evidence || {};
        const observedProjs = evidence.observed_projects || ae.projects_list || [];
        const obsSet = new Set(observedProjs.map((p) => String(p).toLowerCase()));
        const recordedProjs = (evidence.recorded_projects || []).filter((p) => !obsSet.has(String(p).toLowerCase()));
        const projectProjs = observedProjs.length ? observedProjs : recordedProjs;
        const projs = projectProjs.slice(0, 2);
        const moreProjs = projectProjs.length > 2 ? ` +${projectProjs.length - 2}` : '';
        const projectEvidenceLabel = observedProjs.length
          ? 'Scanner'
          : recordedProjs.length || evidence.usage_status === 'recorded_evidence'
            ? 'Ghi nhận'
            : 'Chưa thấy dùng';
        const projCellTitle = observedProjs.length
          ? `Scanner phát hiện: ${observedProjs.join(', ')}${recordedProjs.length ? ` · Ghi nhận thêm: ${recordedProjs.join(', ')}` : ''}`
          : recordedProjs.length
            ? `Chỉ có bản ghi usage (chưa thấy trong scanner gần nhất): ${recordedProjs.join(', ')}`
            : evidence.usage_status === 'recorded_evidence'
              ? 'Có đánh giá thủ công, chưa thấy dấu vết trong project scan'
              : evidence.usage_status === 'inferred_fit'
                ? 'Chưa có dấu vết scanner hay usage record — chỉ có Fit suy luận từ README/metadata'
                : 'Catalog — chưa có dấu vết dependency/import hoặc usage record';
        const velStr = amData.star_velocity_weekly > 0 ? ` (+${fmtNum(amData.star_velocity_weekly)}/wk)` : '';
        const starsStr = amData.stars ? `★ ${fmtNum(amData.stars)}${velStr}` : '';
        const dlStr = amData.npm_weekly_downloads ? `${fmtNum(amData.npm_weekly_downloads)}/wk` : '';
        const relStr = amData.latest_release_tag ? `${amData.latest_release_tag}` : '';
        const subMeta = [starsStr, dlStr, relStr].filter(Boolean).join(' · ');
        const slotKey = global.sfResourceIntel
          ? global.sfResourceIntel.getSlotForResource(res)
          : res.capability_slot || null;
        const cveSev = String(amData.highest_cve_severity || '').toLowerCase();
        const deep = res.deep_summary || {};
        const fitProjs = (deep.applicable_projects || [])
          .filter((fp) => fp && fp.project && !obsSet.has(String(fp.project).toLowerCase()))
          .slice(0, 2);
        const autoSel = res.auto_selection || null;
        const shortSummary = (deep.tldr || res.description || '').slice(0, 115);
        const warnFlags = [];
        if (amData.archived) warnFlags.push('<span class="kz-pill is-err">Archived</span>');
        if (cveSev === 'critical' || cveSev === 'high') {
          warnFlags.push(`<span class="kz-pill is-err">CVE ${esc(cveSev)}</span>`);
        }
        if (amData.version_drift === 'major_behind') warnFlags.push('<span class="kz-pill is-warn">Outdated</span>');
        const scoreBreakdown = formatScoreBreakdown(res);
        const bmStatus = evidence.benchmark && evidence.benchmark.status;
        const trialNote =
          bmStatus === 'winner'
            ? '<div class="mono" style="font-size:10px;color:var(--cyan);margin-top:2px">Benchmark xác minh</div>'
            : bmStatus === 'compared' && res.verdict === 'replaced'
              ? '<div class="mono" style="font-size:10px;color:var(--muted);margin-top:2px">Thay thế sau trial</div>'
              : bmStatus === 'recorded_unverified'
                ? '<div class="mono" style="font-size:10px;color:var(--yellow);margin-top:2px" title="Trial đã ghi nhưng thiếu duration_ms xác minh">Trial chưa xác minh</div>'
                : '';

        return `<tr class="ri-row-clickable" data-sf-action="show-res-detail" data-res-id="${esc(res.id)}" tabindex="0">
      <td>
        <div class="ri-res-head">
          <strong class="ri-res-name">${esc(res.name)}</strong>
          ${slotKey ? `<span class="kz-pill is-ok" title="Active Capability Slot Champion">${esc(slotKey)}</span>` : ''}
          ${res.blueprint ? '<span class="kz-pill is-cyan" title="Đã trích xuất Architectural Blueprint">Blueprint</span>' : ''}
          ${autoSel && autoSel.count ? `<span class="kz-pill is-accent" title="AI đã tự chọn ${autoSel.count} lần (${esc((autoSel.surfaces || []).join(', '))})">AI ×${autoSel.count}</span>` : ''}
          ${res.leverage_tier === 'baseline' ? '<span class="kz-pill">Baseline</span>' : ''}
          ${warnFlags.join('')}
          ${subMeta ? `<span class="mono ri-res-meta">${esc(subMeta)}</span>` : ''}
        </div>
        ${shortSummary ? `<div class="ri-res-desc">${esc(shortSummary)}</div>` : ''}
        ${fitProjs.length ? `<div class="ri-res-fit"><span class="mono" title="Suy luận từ README, topics và project metadata — chưa phải bằng chứng đã dùng">Fit suy luận:</span>${fitProjs.map((fp) => `<span class="tag" title="${esc(fp.reason || '')} · Chưa xác nhận đã dùng">${esc(fp.project)}</span>`).join('')}</div>` : ''}
      </td>
      <td><span class="tag">${esc(res.type)}</span></td>
      <td style="text-align:right">
        <div class="mono" style="font-size:14px;font-weight:700;color:${scoreColor(sc.val)}">${sc.val != null ? sc.val : '—'}</div>
        <div class="mono" style="font-size:10.5px;color:var(--muted)">${esc(scoreBreakdown)}</div>
      </td>
      <td style="font-size:12px" title="${esc(projCellTitle)}">
        ${
          projectProjs.length
            ? `<span class="mono" style="font-size:10px;color:var(--muted);margin-right:3px">${projectEvidenceLabel}</span>${projs.map((p) => `<span class="tag tag-muted">${esc(p)}</span>`).join('')}${moreProjs ? `<span class="mono" style="font-size:10.5px;color:var(--muted)">${moreProjs}</span>` : ''}`
            : evidence.usage_status === 'recorded_evidence'
              ? '<span class="mono" style="font-size:10px;color:var(--muted)">Ghi nhận · thủ công</span>'
              : '<span style="color:var(--muted)">Chưa thấy dùng</span>'
        }
      </td>
      <td style="text-align:right">
        <span class="badge ${verdictBadgeClass(res.verdict)}">${esc(res.verdict)}</span>
        ${trialNote}
      </td>
    </tr>`;
      })
      .join('') || '<tr><td colspan="5" style="text-align:center;color:var(--muted);padding:28px">Không tìm thấy tài nguyên phù hợp</td></tr>'
  }</tbody></table></div></div>`;
  }

  function filterRes(f) {
    state.filter = f;
    renderResources();
  }

  function toggleCompare(id, checked) {
    if (checked && !state.compareList.includes(id)) state.compareList.push(id);
    else state.compareList = state.compareList.filter((x) => x !== id);
    renderResources();
  }

  function clearCompare() {
    state.compareList = [];
    renderResources();
  }

  function quickCompare(ids) {
    state.compareList = Array.from(new Set((ids || []).filter(Boolean)));
    showComparison();
  }

  function openCustomCompare(id) {
    if (!id) return;
    if (!state.compareList.includes(id)) {
      state.compareList = [id, ...state.compareList.filter((x) => x !== id)].slice(0, 12);
    }
    showComparison();
  }

  function addCompareContender() {
    const sel = document.getElementById('cmp-add-select');
    const val = sel && sel.value ? String(sel.value).trim() : '';
    if (!val) return;
    if (!state.compareList.includes(val)) {
      if (state.compareList.length >= 12) {
        showToast('Tối đa 12 đối thủ trong một bảng so sánh', 'var(--yellow)');
        return;
      }
      state.compareList.push(val);
    }
    showComparison();
  }

  function removeCompareContender(id) {
    state.compareList = state.compareList.filter((x) => x !== id);
    showComparison();
  }

  function setResViewMode(mode) {
    const show = (id, v) => {
      const el = document.getElementById(id);
      if (el) el.style.display = v ? '' : 'none';
    };
    show('res-list', mode === 'list');
    show('res-controls', mode === 'list');
    show('res-detail', mode === 'detail');
    show('res-compare', mode === 'compare');
  }

  // ── Detail View ───────────────────────────────────────────
  async function showResDetail(id) {
    if (!id) return;
    const pool = (state.data && state.data.resources) || [];
    let res = pool.find((r) => r.id === id);
    if (!res) {
      try {
        const fetched = await callApi('/api/resources?id=' + encodeURIComponent(id));
        res = (fetched && fetched.resource) || (fetched && Array.isArray(fetched.resources) && fetched.resources[0]) || null;
      } catch (_) {
        res = null;
      }
    }
    if (!res) return;
    state.lastDetail = res;
    const sc = getScore(res);
    const auto = res.auto_metrics || {};
    const amData = auto.data || {};
    const amBreak = auto.score_breakdown || {};
    const ae = res.auto_experience || {};
    const aeBreak = ae.score_breakdown || {};
    const exp = res.experience || {};
    const evidence = res.evidence || {};
    const evidenceUsageLabel = usageStatusLabel(evidence.usage_status);
    const benchmarkLabel = benchmarkStatusLabel(evidence.benchmark);
    const scoreBasisInfo = scoreBasisMeta(sc.basis);
    const obsSet = new Set((evidence.observed_projects || ae.projects_list || []).map((p) => String(p).toLowerCase()));

    const validAlts = (res.alternatives || []).filter((aid) => pool.some((x) => x.id === aid));

    const usageHtml =
      (res.usage || [])
        .map(
          (u) => `
    <div class="release-item">
      <div class="release-dot" style="background:${u.outcome === 'essential' ? 'var(--green)' : u.outcome === 'effective' ? 'var(--accent)' : 'var(--yellow)'}"></div>
      <div class="release-info">
        <div class="release-date">${esc(u.date || '—')} — <strong>${esc(u.project)}</strong></div>
        <div class="release-desc">${esc(u.purpose || '')}</div>
        ${u.notes ? `<div style="font-size:12px;margin-top:3px;color:var(--muted)">📝 ${esc(u.notes)}</div>` : ''}
      </div>
    </div>
  `
        )
        .join('') || '<div style="color:var(--muted);font-size:13px;padding:8px">Chưa có bản ghi sử dụng (usage record).</div>';

    if (global.sfResourceIntel && typeof global.sfResourceIntel.switchTab === 'function') {
      global.sfResourceIntel.switchTab('registry');
    }
    setResViewMode('detail');

    const detailEl = document.getElementById('res-detail');
    if (!detailEl) return;
    detailEl.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:14px;flex-wrap:wrap;gap:8px">
      <button type="button" class="btn btn-sm" onclick="setResViewMode('list')">← Quay lại danh sách</button>
      <div style="display:flex;gap:6px;align-items:center">
        ${res.url ? `<a class="btn btn-sm" href="${esc(safeHref(res.url))}" target="_blank" rel="noopener noreferrer">Mở liên kết ↗</a>` : ''}
        <details class="ri-overflow-menu">
          <summary class="btn btn-sm ri-overflow-trigger" aria-label="Thao tác khác">⋯</summary>
          <div class="ri-overflow-panel" role="menu">
            <button type="button" class="ri-overflow-item" id="detail-enrich-btn" data-sf-action="trigger-enrich" data-res-id="${esc(res.id)}">Làm mới GitHub / npm</button>
            ${String(res.url || '').includes('github.com/') ? `<button type="button" class="ri-overflow-item" data-sf-action="distill-blueprint" data-res-url="${esc(res.url)}">Trích xuất lại Blueprint (0-Disk)</button>` : ''}
            ${String(res.url || '').includes('github.com/') ? `<button type="button" class="ri-overflow-item" data-sf-action="audit-resource" data-res-url="${esc(res.url)}">Chạy lại Audit &amp; Arena</button>` : ''}
            ${validAlts.length ? `<button type="button" class="ri-overflow-item" data-sf-action="quick-compare-alts" data-res-id="${esc(res.id)}">So sánh với giải pháp thay thế (${validAlts.length})</button>` : ''}
            <button type="button" class="ri-overflow-item" data-sf-action="open-custom-compare" data-res-id="${esc(res.id)}">So sánh / Ghi nhận Trial với tài nguyên khác...</button>
            <div class="ri-overflow-sep"></div>
            <button type="button" class="ri-overflow-item" data-sf-action="toggle-res-tier" data-res-id="${esc(res.id)}" data-next-tier="${res.leverage_tier === 'baseline' ? 'high_leverage' : 'baseline'}">${res.leverage_tier === 'baseline' ? 'Đưa lên High-Leverage' : 'Ẩn vào Stack căn bản'}</button>
            <button type="button" class="ri-overflow-item" data-sf-action="rate-resource" data-res-id="${esc(res.id)}">Ghi chú đánh giá thủ công</button>
          </div>
        </details>
      </div>
    </div>

    <div class="grid grid-2">
      <!-- Left: Info + Combined Score -->
      <div>
        <div class="card" style="margin-bottom:16px">
          <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:12px">
            <div>
              <span class="tag">${TYPE_ICONS[res.type] || ''} ${esc(res.type)}</span>
              <span class="badge ${verdictBadgeClass(res.verdict)}" style="margin-left:6px">${VERDICT_ICONS[res.verdict] || ''} ${esc(res.verdict)}</span>
              <h2 style="font-size:20px;margin-top:8px">${esc(res.name)}</h2>
            </div>
            <div style="text-align:right;flex-shrink:0">
              <div style="font-size:32px;font-weight:700;color:${scoreColor(sc.val)};line-height:1">${sc.val != null ? sc.val : '—'}<span style="font-size:14px;color:var(--muted)">/10</span></div>
              <div style="font-size:11px;color:${sc.autoOnly ? 'var(--yellow)' : 'var(--muted)'};margin-top:4px">${sc.icon} ${esc(sc.label)}</div>
            </div>
          </div>
          <div style="margin:12px 0;font-size:13px;line-height:1.5;color:var(--text)">${esc(res.description || '')}</div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;margin:8px 0;font-size:11px">
            <span class="kz-pill ${evidence.usage_status === 'observed' ? 'is-ok' : evidence.usage_status === 'recorded_evidence' ? 'is-cyan' : 'is-warn'}">${esc(evidenceUsageLabel)}</span>
            <span class="kz-pill ${['winner', 'compared'].includes(evidence.benchmark && evidence.benchmark.status) ? 'is-ok' : 'is-warn'}">${esc(benchmarkLabel)}</span>
            <span class="kz-pill ${scoreBasisInfo.tone}">${esc(scoreBasisInfo.label)}</span>
          </div>
          <div style="display:flex;flex-wrap:wrap;gap:4px;margin:8px 0">${(res.tags || []).map((t) => `<span class="tag">${esc(t)}</span>`).join('')}</div>
          <div style="font-size:12px;margin-top:12px;display:flex;flex-direction:column;gap:5px;color:var(--muted)">
            <div>📎 <a href="${esc(safeHref(res.url))}" target="_blank" rel="noopener noreferrer">${esc(res.url || '—')}</a></div>
            <div>👤 Author: <strong style="color:var(--text)">${esc(res.author || '—')}</strong> · 💻 ${esc(res.language || '—')}</div>
            <div>📥 Install: <code style="background:var(--bg);padding:2px 6px;border-radius:4px;color:var(--text)">${esc(res.install_method || '—')}</code></div>
            ${validAlts.length ? `<div>🔄 Alternatives: ${validAlts.map((a) => `<span class="tag">${esc(a)}</span>`).join(' ')}</div>` : ''}
          </div>
          <div id="ri-component-detail" data-repo-url="${esc(res.url || '')}"></div>
          ${res.lessons ? `<div style="margin-top:12px;padding:10px 12px;background:var(--bg);border-left:3px solid var(--accent);border-radius:4px;font-size:12px"><strong>💡 Lessons:</strong> ${esc(res.lessons)}</div>` : ''}
          ${
            res.blueprint
              ? `<div style="margin-top:12px;padding:10px 12px;background:var(--bg);border:1px solid var(--border);border-left:3px solid var(--cyan);border-radius:6px;font-size:12px">
            <div style="font-weight:700;margin-bottom:6px">🏛️ Architectural Blueprint (${esc(res.blueprint.reuse_mode || 'blueprint')})</div>
            ${(res.blueprint.borrowable_patterns || []).length ? `<div style="margin-bottom:5px"><strong>Học được gì:</strong><ul style="margin:3px 0 0 18px">${res.blueprint.borrowable_patterns.map((p) => `<li>${esc(p)}</li>`).join('')}</ul></div>` : ''}
            ${(res.blueprint.future_feature_hooks || []).length ? `<div style="margin-top:5px"><strong>Dùng cho tính năng tương lai:</strong> ${res.blueprint.future_feature_hooks.map((h) => `<span class="tag">${esc(h)}</span>`).join(' ')}</div>` : ''}
            ${res.blueprint.kb_doc_path ? `<div style="margin-top:6px;color:var(--muted)">📄 KB Card: <code>${esc(res.blueprint.kb_doc_path)}</code></div>` : ''}
          </div>`
              : ''
          }
          ${
            res.deep_summary
              ? (() => {
                  const ds = res.deep_summary;
                  const fp = ds.code_footprint || {};
                  const how = ds.how_to_apply || {};
                  const fit = ds.applicable_projects || [];
                  const fut = ds.future_use_cases || [];
                  const flags = [fp.has_cli && 'CLI', fp.has_mcp && 'MCP', fp.has_skill_md && 'SKILL.md', fp.has_api && 'API', fp.has_ui && 'UI'].filter(Boolean);
                  return `<div style="margin-top:12px;padding:12px;background:var(--bg);border:1px solid var(--border);border-left:3px solid var(--green);border-radius:6px;font-size:12px">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px;flex-wrap:wrap">
                <strong>🧠 Auto-Enrich Code &amp; README Summary</strong>
                <span style="font-size:11px;color:var(--muted)">${fp.files_count ? fp.files_count + ' files · ' : ''}${flags.join(' · ') || '0-disk analyzed'}</span>
              </div>
              <div style="line-height:1.5;margin-bottom:8px">${esc(ds.tldr || '')}</div>
              ${(ds.key_capabilities || []).length ? `<div style="margin-bottom:8px"><strong>Năng lực cốt lõi:</strong><ul style="margin:3px 0 0 18px;line-height:1.45">${ds.key_capabilities.map((c) => `<li>${esc(c)}</li>`).join('')}</ul></div>` : ''}
              ${(fp.main_dirs || []).length ? `<div style="margin-bottom:6px;color:var(--muted)">📁 Cấu trúc code: ${fp.main_dirs.map((d) => `<code>${esc(d)}</code>`).join(' ')}</div>` : ''}
              ${how.quick_start_cmd ? `<div style="margin-bottom:6px">⚡ Cài/chạy nhanh (<code>${esc(how.mode || 'apply')}</code>): <code style="background:var(--bg2);padding:2px 6px;border-radius:4px">${esc(how.quick_start_cmd)}</code></div>` : ''}
              ${
                fit.length
                  ? `<div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--border)">
                <div style="font-weight:600;margin-bottom:5px;color:var(--cyan)">🔎 Fit suy luận từ README/metadata (chưa phải bằng chứng đã dùng):</div>
                <div style="display:flex;gap:6px;flex-wrap:wrap">
                  ${fit
                    .map((f) => {
                      const isObs = obsSet.has(String(f.project || '').toLowerCase());
                      return `<span class="tag" title="${esc(f.reason || '')}${isObs ? ' · Đã thấy dấu vết scanner' : ' · Chỉ là fit suy luận, chưa xác nhận đã dùng'}">${isObs ? '✓' : '🔎'} ${esc(f.project)} (${esc(f.status)})</span>`;
                    })
                    .join('')}
                </div>
              </div>`
                  : ''
              }
              ${fut.length ? `<div style="margin-top:7px;font-size:11px;color:var(--muted)">🔮 Ứng dụng tương lai: ${fut.map((u) => `<span class="tag">${esc(u)}</span>`).join(' ')}</div>` : ''}
            </div>`;
                })()
              : ''
          }
          ${(() => {
            const autoSel = res.auto_selection || null;
            if (autoSel && autoSel.count) {
              return `<div style="margin-top:10px;padding:9px 11px;background:var(--bg);border:1px solid rgba(56,189,248,.35);border-left:3px solid var(--cyan);border-radius:6px;font-size:11.5px">
                <strong>🤖 Lịch sử AI tự động chọn (${autoSel.count} lần):</strong>
                ${(autoSel.recent || [])
                  .slice(0, 5)
                  .map(
                    (ev) =>
                      `<div style="margin-top:4px;color:var(--muted)"><span class="mono">${esc((ev.created_at || '').slice(0, 16).replace('T', ' '))}</span> · <strong>${esc(ev.project_slug || 'factory')}</strong> (<code>${esc(ev.surface || 'chat')}</code>)${ev.query_snippet ? ` — "${esc(ev.query_snippet.slice(0, 80))}"` : ''}</div>`
                  )
                  .join('')}
              </div>`;
            }
            const eligible =
              res.auto_pickable != null
                ? Boolean(res.auto_pickable)
                : res.leverage_tier !== 'baseline' &&
                  ['essential', 'effective'].includes(String(res.verdict || '')) &&
                  !(amData && amData.archived);
            return eligible
              ? `<div style="margin-top:10px;padding:8px 10px;background:var(--bg);border:1px solid var(--border);border-radius:6px;font-size:11.5px;color:var(--muted)">🤖 <strong>AI Auto-Select đủ điều kiện:</strong> AI trong Chat, Planning, Director, Review, Fix &amp; Mission có thể tự động gợi ý tài nguyên này khi khớp tác vụ.</div>`
              : `<div style="margin-top:10px;padding:8px 10px;background:var(--bg);border:1px solid var(--border);border-radius:6px;font-size:11.5px;color:var(--muted)">⏸️ <strong>Không tự đưa vào AI Auto-Select:</strong> trạng thái hiện tại là <code>${esc(res.verdict || 'not_tested')}</code>${res.leverage_tier === 'baseline' ? ' (nhóm baseline chỉ chọn khi gọi đích danh)' : ''}.</div>`;
          })()}
          ${
            (res.applied_gates || []).length
              ? `<div style="margin-top:10px;padding:8px 10px;background:var(--bg);border:1px solid var(--border);border-radius:6px;font-size:11.5px">
            <strong>🚀 Lịch sử cổng Apply (${res.applied_gates.length}):</strong>
            ${res.applied_gates
              .slice(0, 4)
              .map(
                (g) =>
                  `<div style="margin-top:4px;display:flex;justify-content:space-between;gap:6px;flex-wrap:wrap"><span>${esc(g.date)} → <strong>${esc(g.target_project)}</strong> (<code>${esc(g.apply_mode)}</code>) · <code>${esc(g.playbook_path || '')}</code></span>${g.conversation_id ? `<button type="button" class="btn btn-xs" data-sf-action="open-conv" data-conv-id="${esc(g.conversation_id)}">💬 Mở Chat ↗</button>` : ''}</div>`
              )
              .join('')}
          </div>`
              : ''
          }
          ${
            (res.drift_remediations || []).length
              ? `<div style="margin-top:10px;padding:8px 10px;background:var(--bg);border:1px solid rgba(210,153,34,.4);border-radius:6px;font-size:11.5px">
            <strong>🔧 Lịch sử Fix Drift / CVE (${res.drift_remediations.length}):</strong>
            ${res.drift_remediations
              .slice(0, 4)
              .map(
                (g) =>
                  `<div style="margin-top:4px;display:flex;justify-content:space-between;gap:6px;flex-wrap:wrap"><span>${esc(g.date)} · <strong>${esc(g.target_project)}</strong> (<code>${esc(g.current_version || '?')} → ${esc(g.target_version || '?')}</code>)</span>${g.conversation_id ? `<button type="button" class="btn btn-xs" data-sf-action="open-conv" data-conv-id="${esc(g.conversation_id)}">💬 Mở Chat ↗</button>` : ''}</div>`
              )
              .join('')}
          </div>`
              : ''
          }
          ${sc.autoOnly ? `<div style="margin-top:12px;padding:10px 12px;background:rgba(210,153,34,.1);border:1px solid var(--yellow);border-radius:6px;font-size:12px;color:var(--yellow)">⚡ <strong>Chỉ điểm hệ sinh thái (Ecosystem only)</strong> — Chưa có lớp trải nghiệm thực tế (scanner hoặc đánh giá thủ công). Hệ thống không tự tạo điểm tổng hợp.</div>` : ''}
        </div>

        <!-- Layer 2: Auto Experience -->
        <div class="card">
          <h3>🔬 Layer 2: Trải nghiệm từ Scanner (60% cùng Layer 1; 45% nếu có đánh giá thủ công) — ${ae.experience_score != null ? ae.experience_score + '/10' : 'Chưa có dữ liệu scanner'}</h3>
          <div style="font-size:11px;color:var(--muted);margin-bottom:10px">${ae.scanned_at ? 'Auto-scanned: ' + esc(ae.scanned_at) : 'Sẽ tự động cập nhật khi scanner thấy dấu vết trong project'}</div>
          ${
            ae.experience_score != null
              ? `
            <div class="meta-grid">
              <div class="meta-box"><div class="k">Projects</div><div class="v">${ae.usage_spread || 0}</div></div>
              <div class="meta-box"><div class="k">Imports / Depth</div><div class="v">${ae.total_imports || 0}</div></div>
              <div class="meta-box"><div class="k">Longevity</div><div class="v">${ae.max_age_days ? ae.max_age_days + 'd' : '—'}</div></div>
              <div class="meta-box"><div class="k">Fix Commits</div><div class="v" style="color:${(ae.fix_commits || 0) > 3 ? 'var(--yellow)' : 'var(--green)'}">${ae.fix_commits || 0}</div></div>
              <div class="meta-box"><div class="k">Build Health</div><div class="v">${Math.round((ae.build_health_rate || 0) * 100)}%</div></div>
            </div>
            ${(ae.removed_from || []).length ? `<div style="margin:8px 0;padding:8px;background:rgba(248,81,73,.12);border:1px solid var(--red);border-radius:6px;font-size:12px;color:var(--red)">⚠️ Đã từng bị gỡ bỏ khỏi: ${esc(ae.removed_from.join(', '))}</div>` : ''}
            ${Object.entries(aeBreak)
              .map(
                ([k, v]) => `
              <div class="bar-container">
                <div class="bar-label"><span>${esc(AE_LABELS[k] || k)}</span><span style="color:var(--muted)">${esc(v)}/10</span></div>
                <div class="bar"><div class="bar-fill" style="width:${Math.min(100, Number(v) * 10 || 0)}%;background:${scoreColor(v)}"></div></div>
              </div>
            `
              )
              .join('')}
            <div style="margin-top:10px;font-size:12px">
              <div style="margin-bottom:4px">📁 Projects: ${(ae.projects_list || []).map((p) => `<span class="tag">${esc(p)}</span>`).join(' ') || '—'}</div>
              <div style="color:var(--muted)">🏷️ Versions: ${esc((ae.versions_used || []).join(', ')) || '—'}</div>
            </div>
          `
              : '<div style="color:var(--muted);font-size:12px">Chưa phát hiện dấu vết dùng trong lần scan project gần nhất.</div>'
          }
          <div style="margin-top:12px;padding:9px 11px;background:rgba(210,153,34,.08);border:1px solid rgba(210,153,34,.35);border-radius:6px;font-size:11.5px;color:var(--muted)">
            🧪 <strong style="color:var(--text)">Task benchmark kiểu Harness²:</strong> ${esc(benchmarkLabel)}. Điểm hiện tại không tự chạy cùng một task trên nhiều biến thể, không đo chất lượng đầu ra hay chi phí đầy đủ. Dùng Trial Protocol để có bằng chứng so sánh.
          </div>
        </div>
      </div>

      <!-- Right: Layer 1 Auto Metrics + Manual Evidence -->
      <div>
        <div class="card" style="margin-bottom:16px">
          <h3>⚡ Layer 1: Điểm hệ sinh thái (40%) — ${auto.auto_score != null ? auto.auto_score + '/10' : 'Chưa fetch'}</h3>
          <div style="font-size:11px;color:var(--muted);margin-bottom:10px">${auto.fetched_at ? 'GitHub/npm/PyPI popularity &amp; health signals · ' + esc(auto.fetched_at) : 'Mở menu "⋯ → Làm mới GitHub / npm" ở góc trên để lấy dữ liệu'} · chưa phải task benchmark</div>
          ${amData.archived ? `<div style="margin-bottom:10px;padding:8px;background:rgba(248,81,73,.12);border:1px solid var(--red);border-radius:6px;font-size:12px;color:var(--red)">⚠️ Repo đã bị ARCHIVED trên GitHub!</div>` : ''}
          ${
            auto.auto_score != null
              ? `
            <div class="meta-grid">
              <div class="meta-box"><div class="k">Stars</div><div class="v">⭐ ${fmtNum(amData.stars)}${amData.star_velocity_weekly > 0 ? ` (+${fmtNum(amData.star_velocity_weekly)}/wk)` : ''}</div></div>
              <div class="meta-box"><div class="k">Forks</div><div class="v">🍴 ${fmtNum(amData.forks)}</div></div>
              <div class="meta-box"><div class="k">Contributors</div><div class="v">👥 ${fmtNum(amData.contributors)}${amData.active_committers_90d != null ? ` (${amData.active_committers_90d} active 90d)` : ''}</div></div>
              <div class="meta-box"><div class="k">Last Commit</div><div class="v">${amData.last_commit ? esc(String(amData.last_commit).slice(0, 10)) : '—'}</div></div>
              <div class="meta-box"><div class="k">Latest Release</div><div class="v">${amData.latest_release_tag ? esc(amData.latest_release_tag) : '—'}${amData.version_drift && amData.version_drift !== 'unknown' ? ` (${esc(amData.version_drift)})` : ''}</div></div>
              <div class="meta-box"><div class="k">Releases/yr</div><div class="v">${amData.releases_per_year != null ? esc(amData.releases_per_year) : '—'}</div></div>
              <div class="meta-box"><div class="k">npm / week</div><div class="v">${fmtNum(amData.npm_weekly_downloads)}</div></div>
              <div class="meta-box"><div class="k">License / CVE</div><div class="v">${esc(amData.license || '—')}${amData.highest_cve_severity && amData.highest_cve_severity !== 'none' ? ` · ⚠ ${esc(amData.highest_cve_severity)}` : ''}</div></div>
            </div>
            ${
              (amData.applicable_advisories || []).length
                ? `<div style="margin:10px 0;padding:10px 12px;background:rgba(248,81,73,.09);border:1px solid rgba(248,81,73,.45);border-radius:6px;font-size:12px">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px;flex-wrap:wrap">
                <strong style="color:var(--red)">🛡️ Security Advisories ảnh hưởng dự án (${amData.applicable_advisories.length})</strong>
                <button type="button" class="btn btn-xs" style="border-color:var(--red);color:var(--red)" data-sf-action="open-drift-fix" data-res-id="${esc(res.id)}" data-drift-kind="security_advisory">🔧 Fix CVE</button>
              </div>
              ${amData.applicable_advisories
                .slice(0, 5)
                .map((adv) => {
                  const aid = adv.cve_id || adv.ghsa_id || 'GHSA';
                  const projs = (adv.affected_projects || []).map((p) => `${p.project} (${p.version})`).join(', ');
                  return `<div style="margin-top:5px;padding-top:5px;border-top:1px solid rgba(248,81,73,.2)">
                  <div><strong>[${esc(String(adv.severity || '').toUpperCase())}]</strong> ${adv.html_url ? `<a href="${esc(safeHref(adv.html_url))}" target="_blank" rel="noopener noreferrer">${esc(aid)} ↗</a>` : esc(aid)} <span class="mono" style="color:var(--muted)">(${esc(adv.vulnerable_version_range || '—')}${adv.first_patched_version ? ' → fix: ' + esc(adv.first_patched_version) : ''})</span></div>
                  ${adv.summary ? `<div style="color:var(--text);margin-top:2px">${esc(adv.summary)}</div>` : ''}
                  ${projs ? `<div style="color:var(--muted);font-size:11px;margin-top:2px">Ảnh hưởng: ${esc(projs)}</div>` : ''}
                </div>`;
                })
                .join('')}
            </div>`
                : amData.repo_advisories_count > 0
                  ? `<div style="margin:8px 0;padding:7px 10px;background:rgba(63,185,80,.08);border:1px solid rgba(63,185,80,.35);border-radius:6px;font-size:11.5px;color:var(--green)">✓ Đã kiểm tra ${amData.repo_advisories_count} GHSA trên repo — phiên bản đang dùng không bị ảnh hưởng.</div>`
                  : ''
            }
            ${
              (amData.project_drifts || []).length
                ? `<div style="margin:10px 0;padding:10px 12px;background:rgba(210,153,34,.08);border:1px solid rgba(210,153,34,.45);border-radius:6px;font-size:12px">
              <div style="font-weight:600;color:var(--yellow);margin-bottom:6px">📦 Version Drift theo từng project (${amData.project_drifts.length})</div>
              ${amData.project_drifts
                .map(
                  (pd) => `<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:4px 0;border-top:1px solid rgba(210,153,34,.18);flex-wrap:wrap">
                <span><strong>${esc(pd.project)}</strong> <code class="mono">${esc(pd.version)}</code> → <code class="mono">${esc(pd.latest)}</code> <span class="badge ${pd.drift === 'major_behind' ? 'badge-danger' : 'badge-paused'}" style="font-size:10px;padding:1px 5px">${esc(pd.drift)}</span></span>
                <button type="button" class="btn btn-xs" data-sf-action="open-drift-fix" data-res-id="${esc(res.id)}" data-drift-kind="version_drift" data-target-project="${esc(pd.project)}">🔧 Upgrade</button>
              </div>`
                )
                .join('')}
            </div>`
                : ''
            }
            ${Object.entries(amBreak)
              .map(
                ([k, v]) => `
              <div class="bar-container">
                <div class="bar-label"><span>${esc(AUTO_LABELS[k] || k)}</span><span style="color:var(--muted)">${esc(v)}/10</span></div>
                <div class="bar"><div class="bar-fill" style="width:${Math.min(100, Number(v) * 10 || 0)}%;background:${scoreColor(v)}"></div></div>
              </div>
            `
              )
              .join('')}
          `
              : '<div style="color:var(--muted);font-size:12px">Chưa có dữ liệu GitHub/npm (mở menu "⋯ → Làm mới GitHub / npm" ở góc trên).</div>'
          }
        </div>

        <div class="card">
          <h3>🧪 Đánh giá thủ công (55% của Layer 2 khi có cả Scanner) — ${exp.experience_score != null ? exp.experience_score + '/10' : 'Chưa có'}</h3>
          ${
            exp.experience_score != null
              ? `
            <div class="meta-grid">
              <div class="meta-box"><div class="k">Setup Time</div><div class="v">${exp.setup_time_minutes != null ? exp.setup_time_minutes + 'm' : '—'}</div></div>
              <div class="meta-box"><div class="k">Integration LOC</div><div class="v">${exp.integration_loc != null ? exp.integration_loc : '—'}</div></div>
              <div class="meta-box"><div class="k">Bugs Hit</div><div class="v">${exp.bugs_hit != null ? exp.bugs_hit : '—'}</div></div>
              <div class="meta-box"><div class="k">Docs Ratio</div><div class="v">${exp.docs_lookup_ratio != null ? exp.docs_lookup_ratio : '—'}</div></div>
              <div class="meta-box"><div class="k">Reuse?</div><div class="v">${exp.would_use_again === true ? '✅ Yes' : exp.would_use_again === false ? '❌ No' : '—'}</div></div>
            </div>
            ${exp.evidence_notes ? `<div style="margin-top:8px;padding:8px;background:var(--bg);border-radius:4px;font-size:12px">📝 ${esc(exp.evidence_notes)}</div>` : ''}
          `
              : `<div style="color:var(--muted);font-size:12px">Không bắt buộc. Mở menu "⋯ → Ghi chú đánh giá thủ công" ở góc trên nếu muốn bổ sung số đo thực tế.</div>`
          }
        </div>
      </div>
    </div>

    <div class="card"><h3>📊 Lịch sử ghi nhận (Usage Records · ${(res.usage || []).length})</h3>${usageHtml}</div>
  `;
    if (global.sfResourceIntel && typeof global.sfResourceIntel.updateComponentDetail === 'function') {
      global.sfResourceIntel.updateComponentDetail();
    }
  }

  // ── Head-to-Head Comparison View (universal contender picker) ─
  function renderComparePickerBar() {
    const currentPool = (state.data && state.data.resources) || [];
    const allPool = state.catalogPool.length >= currentPool.length ? state.catalogPool : currentPool;
    const available = allPool
      .filter((x) => !state.compareList.includes(x.id))
      .slice()
      .sort((a, b) => String(a.name || a.id).localeCompare(String(b.name || b.id)));
    const chips = state.compareList
      .map((cid) => {
        const found = allPool.find((x) => x.id === cid);
        const lbl = found ? found.name : cid;
        return `<span class="tag" style="display:inline-flex;align-items:center;gap:5px">${esc(lbl)} <button type="button" class="btn btn-xs" style="padding:0 4px;line-height:1.2" data-sf-action="remove-compare-contender" data-res-id="${esc(cid)}" aria-label="Bỏ ${esc(lbl)}">×</button></span>`;
      })
      .join('');
    return `
      <div class="card" style="margin-bottom:14px;padding:12px 14px">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
            <strong style="font-size:12.5px">Đối thủ đang chọn (${state.compareList.length}/12):</strong>
            ${chips || '<span style="color:var(--muted);font-size:12px">Chưa chọn tài nguyên nào</span>'}
          </div>
          ${
            available.length
              ? `<div style="display:flex;align-items:center;gap:6px">
            <select id="cmp-add-select" class="input-dark ri-mini-select" aria-label="Chọn thêm tài nguyên để so sánh">
              <option value="">+ Chọn tài nguyên để ghép cặp...</option>
              ${available.map((x) => `<option value="${esc(x.id)}">${esc(x.name)} (${esc(x.type)})</option>`).join('')}
            </select>
            <button type="button" class="btn btn-xs btn-primary" data-sf-action="add-compare-contender">+ Thêm</button>
          </div>`
              : ''
          }
        </div>
      </div>
    `;
  }

  async function showComparison() {
    if (global.sfResourceIntel && typeof global.sfResourceIntel.switchTab === 'function') {
      global.sfResourceIntel.switchTab('registry');
    }
    setResViewMode('compare');
    const host = document.getElementById('res-compare');
    if (!host) return;

    if (state.searchQ && state.catalogPool.length < 2) {
      try {
        const bl = state.includeBaseline ? '&include_baseline=1' : '&include_baseline=0';
        const full = await callApi('/api/resources?significant=all&sort=' + encodeURIComponent(state.sort) + bl);
        if (full && Array.isArray(full.resources)) {
          state.catalogPool = full.resources.slice();
        }
      } catch (_) {}
    }

    const headerBar = `
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:14px">
        <button type="button" class="btn btn-sm" onclick="setResViewMode('list')">← Back to Registry</button>
        <button type="button" class="btn btn-sm" onclick="clearCompare();setResViewMode('list')">✕ Clear Selection</button>
      </div>
      ${renderComparePickerBar()}
    `;

    if (state.compareList.length < 2) {
      host.innerHTML = `${headerBar}<div class="card" style="text-align:center;color:var(--muted);padding:28px">Chọn ít nhất <strong>2 tài nguyên</strong> ở thanh phía trên để xem ma trận so sánh và ghi nhận Trial Protocol.</div>`;
      return;
    }

    const data = await callApi('/api/resources/compare?ids=' + encodeURIComponent(state.compareList.join(',')));
    const resources = data.resources || [];
    const trials = data.trials || [];
    if (resources.length < 2) {
      host.innerHTML = `${headerBar}<div class="card" style="text-align:center;color:var(--muted);padding:28px">Cần ít nhất 2 tài nguyên tồn tại trong registry để so sánh.</div>`;
      return;
    }

    const rowSpec = [
      { label: '🎯 Điểm hiển thị', higher: true, val: (r) => getScore(r).val, fmt: (v, r) => (v != null ? `${v}/10 (${getScore(r).label})` : '—') },
      { label: '⚡ Layer 1: Điểm hệ sinh thái (40%)', higher: true, val: (r) => r.auto_metrics && r.auto_metrics.auto_score, fmt: (v) => (v != null ? v + '/10' : '—') },
      { label: '⭐ GitHub Stars', higher: true, val: (r) => r.auto_metrics && r.auto_metrics.data && r.auto_metrics.data.stars, fmt: (v) => (v != null ? fmtNum(v) : '—') },
      { label: '👥 Contributors', higher: true, val: (r) => r.auto_metrics && r.auto_metrics.data && r.auto_metrics.data.contributors, fmt: (v) => (v != null ? fmtNum(v) : '—') },
      { label: '📦 Releases / yr', higher: true, val: (r) => r.auto_metrics && r.auto_metrics.data && r.auto_metrics.data.releases_per_year, fmt: (v) => (v != null ? v : '—') },
      { label: '📥 npm Downloads / wk', higher: true, val: (r) => r.auto_metrics && r.auto_metrics.data && r.auto_metrics.data.npm_weekly_downloads, fmt: (v) => (v != null ? fmtNum(v) : '—') },
      { label: '🔬 Layer 2: Trải nghiệm Scanner', higher: true, val: (r) => r.auto_experience && r.auto_experience.experience_score, fmt: (v) => (v != null ? v + '/10' : '—') },
      { label: '📁 Projects Scanner', higher: true, val: (r) => r.auto_experience && r.auto_experience.usage_spread, fmt: (v) => (v != null ? v : '0') },
      { label: '📥 Imports / Usage Depth', higher: true, val: (r) => r.auto_experience && r.auto_experience.total_imports, fmt: (v) => (v != null ? v : '0') },
      { label: '⏳ Longevity (days)', higher: true, val: (r) => (r.auto_experience && r.auto_experience.max_age_days) || null, fmt: (v) => (v != null ? v + 'd' : '—') },
      { label: '🐛 Fix Commits (lower=better)', higher: false, val: (r) => (r.auto_experience && r.auto_experience.usage_spread ? r.auto_experience.fix_commits : null), fmt: (v) => (v != null ? v : '—') },
      { label: '🏗️ Build Health', higher: true, val: (r) => (r.auto_experience && r.auto_experience.usage_spread ? Math.round((r.auto_experience.build_health_rate || 0) * 100) : null), fmt: (v) => (v != null ? v + '%' : '—') },
    ];

    const winCounts = {};
    resources.forEach((r) => {
      winCounts[r.id] = 0;
    });

    const rowsHtml = rowSpec
      .map((row) => {
        const vals = resources.map((r) => row.val(r));
        const nums = vals.filter((v) => v != null && !Number.isNaN(Number(v)));
        const best = nums.length >= 2 ? (row.higher ? Math.max(...nums) : Math.min(...nums)) : null;
        const allEqual = nums.length >= 2 && nums.every((v) => v === best);
        return `<tr>
      <td><strong>${row.label}</strong></td>
      ${resources
        .map((r, idx) => {
          const v = vals[idx];
          const isWin = best != null && !allEqual && v === best;
          if (isWin) winCounts[r.id]++;
          return `<td style="text-align:center" class="${isWin ? 'win-cell' : ''}">${row.fmt(v, r)}${isWin ? ' ✓' : ''}</td>`;
        })
        .join('')}
    </tr>`;
      })
      .join('');

    const ranked = resources
      .slice()
      .sort((a, b) => winCounts[b.id] - winCounts[a.id] || (getScore(b).val || 0) - (getScore(a).val || 0));
    const top = ranked[0];
    const second = ranked[1];
    const anyUntested = resources.some((r) =>
      r.evidence && r.evidence.usage_status
        ? r.evidence.usage_status !== 'observed'
        : !(r.auto_experience && r.auto_experience.usage_spread)
    );
    const blockedForTrial = resources.filter((r) => r.trial_eligible === false);
    const gap = winCounts[top.id] - winCounts[second.id];
    const recText =
      gap >= 3 && !anyUntested
        ? `🏆 <strong>Ưu thế theo chỉ số hiện tại: ${esc(top.name)}</strong> (thắng ${winCounts[top.id]} chỉ số vs ${winCounts[second.id]} của ${esc(second.name)}). Chạy Trial Protocol bên dưới nếu cần benchmark cùng một tác vụ.`
        : anyUntested
          ? `🧪 <strong>Cần chạy Trial Protocol:</strong> Một số lựa chọn chưa có dấu vết sử dụng thực tế trong project scan (chỉ có điểm hệ sinh thái hoặc ghi nhận). Hãy đo cùng 1 tác vụ chuẩn với thời gian chạy dương cho từng bên.`
          : `⚖️ <strong>Sát nút (${winCounts[top.id]} vs ${winCounts[second.id]}):</strong> Chạy Trial Protocol đo thời gian chạy dương, Setup Time, Task LOC và Issues Hit để chốt Winner.`;

    host.innerHTML = `
    ${headerBar}

    <div class="status-banner" style="border-color:var(--accent);color:var(--text);margin-bottom:16px">
      <div>${recText}</div>
    </div>

    <div class="card" style="margin-bottom:16px">
      <h3>⚔️ Head-to-Head Matrix (${resources.length} contenders)</h3>
      <div class="table-wrap">
        <table>
          <thead><tr>
            <th>Metric</th>
            ${resources.map((r) => `<th style="text-align:center">${esc(r.name)}<br><span style="font-weight:400;color:var(--cyan)">${winCounts[r.id]} wins</span></th>`).join('')}
          </tr></thead>
          <tbody>
            <tr>
              <td><strong>Verdict</strong></td>
              ${resources.map((r) => `<td style="text-align:center"><span class="badge ${verdictBadgeClass(r.verdict)}">${VERDICT_ICONS[r.verdict] || ''} ${esc(r.verdict)}</span></td>`).join('')}
            </tr>
            <tr>
              <td><strong>Nguồn bằng chứng dùng</strong></td>
              ${resources.map((r) => `<td style="text-align:center;font-size:12px">${esc(usageStatusShort((r.evidence || {}).usage_status))}</td>`).join('')}
            </tr>
            <tr>
              <td><strong>Task benchmark</strong></td>
              ${resources.map((r) => `<td style="text-align:center;font-size:12px">${esc(benchmarkStatusLabel((r.evidence || {}).benchmark))}</td>`).join('')}
            </tr>
            <tr>
              <td><strong>Điều kiện ghi nhận Trial</strong></td>
              ${resources
                .map((r) =>
                  r.trial_eligible === false
                    ? `<td style="text-align:center;font-size:11.5px;color:var(--yellow)" title="${esc(r.trial_block_reason || '')}">⚠ ${esc(r.trial_block_reason || 'Chưa đủ điều kiện')}</td>`
                    : `<td style="text-align:center;font-size:11.5px;color:var(--green)">✓ Đủ điều kiện</td>`
                )
                .join('')}
            </tr>
            <tr>
              <td><strong>📅 Last Commit</strong></td>
              ${resources.map((r) => `<td style="text-align:center;font-size:12px">${r.auto_metrics && r.auto_metrics.data && r.auto_metrics.data.last_commit ? esc(String(r.auto_metrics.data.last_commit).slice(0, 10)) : '—'}</td>`).join('')}
            </tr>
            ${rowsHtml}
          </tbody>
        </table>
      </div>
    </div>

    ${
      trials.length
        ? `<div class="card" style="margin-bottom:16px"><h3>📋 Past Head-to-Head Trials (${trials.length})</h3>${trials
            .map((t) => {
              const statusBadge = t.verified
                ? '<span class="kz-pill is-ok">Benchmark xác minh</span>'
                : t.winner_id
                  ? '<span class="kz-pill is-warn">Thiếu duration_ms xác minh</span>'
                  : '<span class="kz-pill">Bản nháp</span>';
              const timing = (t.contenders || [])
                .map((c) => `${c.id}${c.duration_ms != null ? ` (${c.duration_ms}ms)` : ''}`)
                .join(' vs ');
              return `
      <div class="release-item"><div class="release-dot" style="background:${t.verified ? 'var(--green)' : 'var(--yellow)'}"></div><div class="release-info">
        <div class="release-date">${esc(t.date)} — <strong>${esc(t.task)}</strong> ${statusBadge}</div>
        <div class="release-desc">🏆 Winner: <strong style="color:${t.verified ? 'var(--green)' : 'var(--muted)'}">${esc(t.winner_id || '— (nháp)')}</strong>${timing ? ' · ' + esc(timing) : ''}${t.notes ? ' · ' + esc(t.notes) : ''}</div>
      </div></div>
    `;
            })
            .join('')}</div>`
        : ''
    }

    <div class="card">
      <h3>So sánh cùng tác vụ</h3>
      <p>Chọn bên thắng để xếp hạng essential và đánh dấu các bên còn lại replaced. Bỏ trống để lưu nháp.</p>
      ${
        blockedForTrial.length
          ? `<div style="margin-top:8px;padding:8px 10px;background:rgba(210,153,34,.08);border:1px solid rgba(210,153,34,.4);border-radius:6px;font-size:12px;color:var(--yellow)">⚠️ Không thể chốt Winner vì ${blockedForTrial.map((x) => `<strong>${esc(x.name)}</strong> (${esc(x.trial_block_reason || 'chưa đủ điều kiện')})`).join(', ')}. Bạn vẫn có thể lưu nháp so sánh.</div>`
          : ''
      }
      <div class="form-grid-2" style="margin-top:12px">
        <div class="form-group"><label>Standard Task / Scenario *</label><input id="trial-task" placeholder="VD: Tạo popup extension / Crawl Cloudflare site / Review PR"></div>
        <div class="form-group"><label>Bên thắng</label><select id="trial-winner"><option value="">Lưu nháp</option>${blockedForTrial.length ? '' : resources.map((r) => `<option value="${esc(r.id)}">${esc(r.name)}</option>`).join('')}</select></div>
        ${resources.map((r) => `<label class="form-group">${esc(r.name)} · thời gian chạy (ms)<input type="number" min="0" step="any" data-trial-id="${esc(r.id)}"></label>`).join('')}
      </div>
      <div class="form-group"><label>Evidence Notes (Setup min · Task LOC · Issues · Build sec)</label><input id="trial-notes" placeholder="VD: Winner setup 3m, 45 LOC, 0 bugs vs đối thủ 12m, 2 bugs"></div>
      <div style="text-align:right"><button type="button" class="btn btn-primary" onclick="submitTrial()">Lưu kết quả</button></div>
    </div>
  `;
  }

  async function submitTrial() {
    const task = document.getElementById('trial-task').value.trim();
    const winner = document.getElementById('trial-winner').value;
    const notes = document.getElementById('trial-notes').value.trim();
    if (!task) {
      showToast('Nhập tác vụ cần so sánh', 'var(--red)');
      return;
    }
    const contenders = Array.from(document.querySelectorAll('#res-compare [data-trial-id]'), (el) => ({
      id: el.dataset.trialId,
      duration_ms: el.value === '' ? null : el.valueAsNumber,
    }));
    if (winner && (!notes || contenders.some((c) => !(Number.isFinite(c.duration_ms) && c.duration_ms > 0)))) {
      showToast('Cần ghi chú và thời gian chạy dương hữu hạn của từng bên', 'var(--red)');
      return;
    }
    const data = await callApi('/api/resources/trial', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ task, contenders, winner_id: winner, notes }),
    });
    if (data.ok) {
      showToast(winner ? 'Đã lưu kết quả và cập nhật xếp loại' : 'Đã lưu nháp, giữ nguyên xếp loại');
      await loadResources();
      showComparison();
    } else {
      showToast('❌ ' + data.error, 'var(--red)');
    }
  }

  // ── Add / Rate Modals ─────────────────────────────────────
  function showAddResource() {
    document.getElementById('add-resource-modal')?.classList.add('show');
    setTimeout(() => {
      const el = document.getElementById('ar-url');
      if (el) el.focus();
    }, 50);
  }

  function hideAddResource() {
    document.getElementById('add-resource-modal')?.classList.remove('show');
  }

  async function addResource() {
    const url = document.getElementById('ar-url').value.trim();
    const name = document.getElementById('ar-name').value.trim();
    if (!url) {
      showToast('Nhập link GitHub / npm / PyPI (hoặc owner/repo)', 'var(--red)');
      return;
    }
    const btn = document.getElementById('ar-submit-btn');
    btn.disabled = true;
    btn.textContent = '⏳ Adding & Enriching...';
    try {
      const tags = document
        .getElementById('ar-tags')
        .value.split(',')
        .map((t) => t.trim())
        .filter(Boolean);
      const data = await callApi('/api/resources/add', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name,
          url,
          type: document.getElementById('ar-type').value,
          description: document.getElementById('ar-desc').value.trim(),
          tags,
          install_method: document.getElementById('ar-install').value.trim(),
          auto_enrich: document.getElementById('ar-auto-enrich').checked,
        }),
      });
      if (data.ok) {
        const r = data.resource || {};
        const sc = r.auto_metrics && r.auto_metrics.auto_score;
        const shownName = r.name || name || url;
        showToast(`✅ Added ${shownName}` + (sc != null ? ` (⚡ Auto Score: ${sc}/10)` : ''));
        hideAddResource();
        document.getElementById('ar-name').value = '';
        document.getElementById('ar-url').value = '';
        document.getElementById('ar-desc').value = '';
        document.getElementById('ar-tags').value = '';
        document.getElementById('ar-install').value = '';
        document.getElementById('ar-type').value = 'auto';
        const adv = document.getElementById('ar-advanced');
        if (adv) adv.open = false;
        await loadResources();
      } else {
        showToast('❌ ' + data.error, 'var(--red)');
      }
    } finally {
      btn.disabled = false;
      btn.textContent = 'Add & Enrich';
    }
  }

  function showRateResource(id) {
    const pool = (state.data && state.data.resources) || [];
    const res = pool.find((r) => r.id === id) || (state.lastDetail && state.lastDetail.id === id ? state.lastDetail : null);
    if (!res) return;
    document.getElementById('rr-name').textContent = res.name;
    document.getElementById('rr-id').value = id;
    const exp = res.experience || {};
    document.getElementById('rr-setup').value = exp.setup_time_minutes ?? '';
    document.getElementById('rr-loc').value = exp.integration_loc ?? '';
    document.getElementById('rr-bugs').value = exp.bugs_hit ?? '';
    document.getElementById('rr-docs').value = exp.docs_lookup_ratio ?? '';
    document.getElementById('rr-reuse').value = exp.would_use_again != null ? String(exp.would_use_again) : '';
    document.getElementById('rr-verdict').value = res.verdict || 'not_tested';
    document.getElementById('rr-notes').value = exp.evidence_notes || '';
    document.getElementById('rr-lessons').value = res.lessons || '';
    document.getElementById('rate-resource-modal')?.classList.add('show');
  }

  function hideRateResource() {
    document.getElementById('rate-resource-modal')?.classList.remove('show');
  }

  async function submitRating() {
    const id = document.getElementById('rr-id').value;
    const setup = document.getElementById('rr-setup').value;
    const loc = document.getElementById('rr-loc').value;
    const bugs = document.getElementById('rr-bugs').value;
    const docs = document.getElementById('rr-docs').value;
    const reuse = document.getElementById('rr-reuse').value;
    const data = await callApi('/api/resources/rate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        id,
        experience: {
          setup_time_minutes: setup !== '' ? parseInt(setup, 10) : null,
          integration_loc: loc !== '' ? parseInt(loc, 10) : null,
          bugs_hit: bugs !== '' ? parseInt(bugs, 10) : null,
          docs_lookup_ratio: docs !== '' ? parseFloat(docs) : null,
          would_use_again: reuse ? reuse === 'true' : null,
          evidence_notes: document.getElementById('rr-notes').value.trim(),
        },
        verdict: document.getElementById('rr-verdict').value,
        lessons: document.getElementById('rr-lessons').value.trim(),
      }),
    });
    if (data.ok) {
      showToast('✅ Saved evidence!');
      hideRateResource();
      await loadResources();
      showResDetail(id);
    } else {
      showToast('❌ ' + data.error, 'var(--red)');
    }
  }

  const exportsObj = {
    state,
    setResData,
    getScore,
    formatScoreBreakdown,
    usageStatusLabel,
    usageStatusShort,
    scoreBasisMeta,
    benchmarkStatusLabel,
    verdictBadgeClass,
    loadResources,
    toggleIncludeBaseline,
    toggleResourceTier,
    onSearchInput,
    onSortChange,
    triggerRescan,
    triggerEnrich,
    renderResources,
    filterRes,
    toggleCompare,
    clearCompare,
    quickCompare,
    openCustomCompare,
    addCompareContender,
    removeCompareContender,
    setResViewMode,
    showResDetail,
    showComparison,
    submitTrial,
    showAddResource,
    hideAddResource,
    addResource,
    showRateResource,
    hideRateResource,
    submitRating,
  };

  global.sfResourceCatalog = exportsObj;
  Object.assign(global, {
    setResData,
    getScore,
    formatScoreBreakdown,
    usageStatusLabel,
    usageStatusShort,
    scoreBasisMeta,
    benchmarkStatusLabel,
    verdictBadgeClass,
    loadResources,
    toggleIncludeBaseline,
    toggleResourceTier,
    onSearchInput,
    onSortChange,
    triggerRescan,
    triggerEnrich,
    renderResources,
    filterRes,
    toggleCompare,
    clearCompare,
    quickCompare,
    openCustomCompare,
    addCompareContender,
    removeCompareContender,
    setResViewMode,
    showResDetail,
    showComparison,
    submitTrial,
    showAddResource,
    hideAddResource,
    addResource,
    showRateResource,
    hideRateResource,
    submitRating,
  });
})(typeof window !== 'undefined' ? window : globalThis);
