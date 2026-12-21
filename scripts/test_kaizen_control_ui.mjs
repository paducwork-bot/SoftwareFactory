import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';

function loadKaizenPanel() {
  const source = readFileSync(new URL('../dashboard/static/kaizen-control.js', import.meta.url), 'utf8');
  const script = source
    .replace(/^import .*api-json\.js.*$/m, '')
    .replaceAll('export ', '');
  const root = {
    isConnected: true,
    innerHTML: '',
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  const ctx = runInNewContext(
    script + '\n({ kzState, parseTaskTitle, renderTaskTags, axisBadge, fmtCycleStart, fmtCycleTimingTitle, resolveCycleDurationMs, renderKaizenPanel, stopKaizenPolling })',
    {
      kzApi: async () => ({ status: 200, data: { ok: true } }),
      AbortController,
      Date,
      Map,
      Set,
      Number,
      String,
      Array,
      Object,
      Math,
      setInterval: () => 1,
      clearInterval: () => {},
      document: { hidden: false, getElementById: () => null },
      window: {},
    },
  );
  ctx.kzState.rootEl = root;
  return { ...ctx, root };
}

function samplePanelData({ withConflict = false } = {}) {
  const mergedCycle = {
    id: 'cyc-merged-1',
    status: 'merged',
    outcome_class: 'MERGED',
    axis: 'energy',
    tokens_used: 780200,
    merged_sha: '5a7aaf8a7c',
    exported_branch: 'kaizen/energy-9359fbfc',
    pushed_remote: 'origin/main',
    summary: 'Gộp tổng (dashboard_ui) → 5a7aaf8a7c (H1 PASS, đồng bộ Deploy & Push)',
  };
  const runningCycle = {
    id: 'cyc-run-1',
    status: 'running',
    outcome_class: 'RUNNING',
    axis: 'space',
    tokens_used: 31,
    summary: '[codex_local/gpt-6.3-astra critique] [Meta-Kaizen] Đo peak allocation của digest',
  };
  const rejectedCycle = {
    id: 'cyc-rej-1',
    status: 'discarded',
    outcome_class: 'REJECTED',
    axis: 'time',
    tokens_used: 338300,
    summary: 'Sai phạm vi kiến trúc',
  };
  const conflictCycle = {
    id: 'cyc-conf-1',
    status: 'exported',
    outcome_class: 'VERIFIED',
    approval_status: 'merge_conflict',
    axis: 'time',
    tokens_used: 410000,
    exported_branch: 'kaizen/time-conflict1',
    summary: 'Nhánh bị xung đột cần chạy lại',
  };
  const successfulCycles = withConflict ? [conflictCycle, mergedCycle] : [mergedCycle];
  const cycles = withConflict
    ? [runningCycle, conflictCycle, mergedCycle, rejectedCycle]
    : [runningCycle, mergedCycle, rejectedCycle];

  return {
    statusData: {
      ok: true,
      director: { enabled: true, cycles_today: 4, max_parallel_cycles: 4, last_tick_at: '2026-12-14T13:24:04Z' },
      governor: { ram_available_mb: 9728, ram_pressure_level: 'normal' },
      min_free_ram_mb: 4096,
      max_parallel_cycles: 4,
      active_parallel_cycles: 1,
      live_cycles: [{
        id: 'cyc-run-1',
        project_slug: 'factory',
        planning_phase: 'space',
        prompt_preview: '[codex_local/gpt-6.3-astra critique] [Meta-Kaizen] Đo peak allocation của digest',
        stage: 'Vừa chạy xong: pytest',
        tokens_used: 0,
        estimated_stream_tokens: 31,
        elapsed_ms: 31000,
        cancellable: true,
      }],
      token_telemetry: { tokens_used_today: 1200000, avg_tokens_per_cycle: 400000 },
      gateway_routing: { execution_gateway: 'agy_local', has_astra_major_critic: true, major_critic_model: 'gpt-6.3-astra' },
      git_sync: {
        has_origin: true,
        kaizen_branch: 'kaizen/live',
        kaizen_ahead_count: 1,
        main_ahead_count: 1,
        pending_exported_count: withConflict ? 1 : 0,
        conflict_exported_count: withConflict ? 1 : 0,
      },
      backlog_status: { phase: 'meta_kaizen', phase_remaining: 2 },
    },
    projectData: {
      profile: { merge_policy: 'auto_merge_main' },
      frontier_snapshot: { composite_score: 100, space_score: 100, time_score: 100, energy_score: 100, git_sha: '3879cb3' },
      opportunities: [
        { id: 'opp-run', status: 'running', axis: 'space', title: '[codex_local/gpt-6.3-astra critique] [Meta-Kaizen] Đo peak allocation của digest', roi_score: 0, expected_gain_pct: 10, estimated_tokens: 546200 },
        { id: 'opp-open', status: 'open', meta_kaizen: true, axis: 'energy', title: '[codex_local/gpt-6.3-astra critique] [Meta-Kaizen] Chuẩn hóa evidence benchmark', roi_score: 1.2, expected_gain_pct: 12, estimated_tokens: 621500, target_paths: ['dashboard/control_plane/kaizen_benchmark.py'] },
      ],
      cycles,
      successful_cycles: successfulCycles,
      // Deliberately larger all-time DB counts to verify filter chips match rendered list instead.
      cycle_outcome_counts: { MERGED: 9, REJECTED: 28, INFRA_ERROR: 55, NEEDS_REVISION: 10 },
      cycle_status_counts: { merged: 9, discarded: 28, failed: 55 },
    },
    scoutData: { slot_matrix: [], watchlist: [], recent_runs: [], knowledge_radar: { items: [] } },
  };
}

test('parseTaskTitle separates bracket tags from task copy', () => {
  const { parseTaskTitle } = loadKaizenPanel();
  const parsed = parseTaskTitle('[codex_local/gpt-6.3-astra critique] [Meta-Kaizen] Đo peak allocation của digest');
  assert.equal(parsed.title, 'Đo peak allocation của digest');
  assert.deepEqual(Array.from(parsed.tags, (t) => t.label), ['gpt-6.3-astra', 'Meta-Kaizen']);
});

test('deduplicates running cycles and already-merged sync items', () => {
  const panel = loadKaizenPanel();
  const sample = samplePanelData({ withConflict: false });
  panel.kzState.statusData = sample.statusData;
  panel.kzState.projectData = sample.projectData;
  panel.kzState.scoutData = sample.scoutData;
  panel.kzState.activeTab = 'cycles';

  panel.renderKaizenPanel();
  const html = panel.root.innerHTML;

  assert.match(html, /Tự động · Auto-sync main/);
  assert.doesNotMatch(html, /kaizen\/live/);
  assert.match(html, /main: \+1 · tự đẩy/);
  assert.match(html, />Push ngay<\/button>/);
  assert.doesNotMatch(html, /btn-primary"[\s\S]*?id="kz-sync-merge-main-btn"/);
  assert.doesNotMatch(html, /Merge tổng &amp; Push/);

  // Duplicate live section is removed; compact 1-line heartbeat links to unified Đang chạy card
  assert.doesNotMatch(html, /kz-live-section/);
  assert.match(html, /kz-heartbeat-line/);
  assert.match(html, /Đang chạy 1\/4 luồng/);
  assert.match(html, /kz-jump-live-btn/);

  // Git Sync bar is compact 1-line: no expanded kz-sync-list when 0 pending/conflict
  assert.match(html, /kz-sync-bar/);
  assert.doesNotMatch(html, /kz-sync-list/);
  assert.match(html, /kz-jump-merged-btn/);

  // Running cycle is excluded from Chu kỳ tab (only 2 completed cycles: merged + rejected)
  assert.match(html, /Tất cả <span class="mono">2<\/span>/);
  assert.match(html, /Thành công <span class="mono">1<\/span>/);
  assert.match(html, /Từ chối <span class="mono">1<\/span>/);
  // All-time mismatched count (55 infra / 28 rejected) must NOT appear in filter chips
  assert.doesNotMatch(html, /Lỗi HT <span class="mono">55<\/span>/);
  assert.doesNotMatch(html, /Từ chối <span class="mono">28<\/span>/);

  // Switch to Hàng đợi tab: running opportunity must NOT be duplicated there
  panel.kzState.activeTab = 'queue';
  panel.renderKaizenPanel();
  const qHtml = panel.root.innerHTML;
  assert.match(qHtml, /Chuẩn hóa evidence benchmark/);
  assert.match(qHtml, /Next #1/);
  assert.doesNotMatch(qHtml, /opp-run/);
  const queuePanelHtml = qHtml.slice(qHtml.indexOf('role="tabpanel"'));
  assert.doesNotMatch(queuePanelHtml, /Đo peak allocation của digest/);
});

test('expands actionable conflict items inside Git Sync bar', () => {
  const panel = loadKaizenPanel();
  const sample = samplePanelData({ withConflict: true });
  panel.kzState.statusData = sample.statusData;
  panel.kzState.projectData = sample.projectData;
  panel.kzState.scoutData = sample.scoutData;

  panel.renderKaizenPanel();
  const html = panel.root.innerHTML;
  assert.match(html, /kz-sync-list/);
  assert.match(html, /kz-requeue-conflict-btn/);
  assert.match(html, /kz-reject-conflict-btn/);
  assert.match(html, /kaizen\/time-conflict1/);
  // Already-merged cycle must NOT appear inside kz-sync-list
  const syncListStart = html.indexOf('kz-sync-list');
  const syncListEnd = html.indexOf('<!-- Compact 1-Line Heartbeat');
  const syncListHtml = html.slice(syncListStart, syncListEnd);
  assert.match(syncListHtml, /kaizen\/time-conflict1/);
  assert.doesNotMatch(syncListHtml, /kaizen\/energy-9359fbfc/);
});

test('distinguishes non-overlapping WIP notice from blocking dirty overlap warning', () => {
  const panel = loadKaizenPanel();
  const sample = samplePanelData({ withConflict: false });
  sample.statusData.git_sync = {
    ...sample.statusData.git_sync,
    pending_exported_count: 1,
    dirty_count: 3,
    dirty_paths: ['dashboard/control_plane/mission_engine.py', 'dashboard/static/mission-control.js'],
    blocking_dirty_count: 0,
    blocking_dirty_paths: [],
  };
  panel.kzState.statusData = sample.statusData;
  panel.kzState.projectData = sample.projectData;
  panel.kzState.scoutData = sample.scoutData;

  panel.renderKaizenPanel();
  const nonBlockingHtml = panel.root.innerHTML;
  assert.match(nonBlockingHtml, /kz-sync-notice is-cyan/);
  assert.match(nonBlockingHtml, /không trùng nhánh Kaizen/);
  assert.doesNotMatch(nonBlockingHtml, /kz-sync-notice is-warn/);

  // Now simulate 1 overlapping dirty file
  sample.statusData.git_sync.blocking_dirty_count = 1;
  sample.statusData.git_sync.blocking_dirty_paths = ['dashboard/control_plane/autonomous_director.py'];
  panel.renderKaizenPanel();
  const blockingHtml = panel.root.innerHTML;
  assert.match(blockingHtml, /kz-sync-notice is-warn/);
  assert.match(blockingHtml, /autonomous_director\.py/);
  assert.doesNotMatch(blockingHtml, /không trùng nhánh Kaizen/);
});

test('System tab focuses on 3D Frontier and links to Resources instead of duplicating Radar UI', () => {
  const panel = loadKaizenPanel();
  const sample = samplePanelData({ withConflict: false });
  sample.scoutData = {
    slot_matrix: [{ slot_key: 'browser-automation', axis_focus: 'time', primary: { resource_id: 'microsoft/playwright' } }],
    watchlist: [{ repo_full_name: 'org/repo', repo_url: 'https://github.com/org/repo', stars: 100 }],
    watchlist_count: 14,
    recent_runs: [{ status: 'completed' }],
    knowledge_radar: { total_items: 96, items: [] },
  };
  panel.kzState.statusData = sample.statusData;
  panel.kzState.projectData = sample.projectData;
  panel.kzState.scoutData = sample.scoutData;
  panel.kzState.activeTab = 'system';

  panel.renderKaizenPanel();
  const html = panel.root.innerHTML;

  assert.match(html, />Hệ thống<\/button>/);
  assert.doesNotMatch(html, /Hệ thống &amp; Radar/);
  assert.match(html, /3D Frontier &amp; Tín hiệu nguồn/);
  assert.match(html, /kz-resource-link-bar/);
  assert.match(html, /1 Capability Slots · 14 Watchlist · 96 Knowledge Radar/);
  assert.match(html, /data-kz-open-resources="discovery"/);
  assert.match(html, /data-kz-open-resources="slots"/);
  assert.doesNotMatch(html, /kz-scout-repo-input/);
  assert.doesNotMatch(html, /kz-scout-eval-btn/);
  assert.doesNotMatch(html, /kz-knowledge-refresh-btn/);
});

test('queue reports file locks and counts work beyond the preview', () => {
  const panel = loadKaizenPanel();
  const sample = samplePanelData();
  sample.statusData.factory_open_opportunities_count = 92;
  sample.statusData.director.last_tick_summary = {
    blocked_opportunities: { 'opp-open': 'target_paths_dirty_in_live_repo' },
  };
  Object.assign(panel.kzState, sample, { activeTab: 'queue' });
  panel.renderKaizenPanel();
  assert.match(panel.root.innerHTML, /Chờ commit/);
  assert.match(panel.root.innerHTML, /Hiển thị 1\/92/);
  assert.doesNotMatch(panel.root.innerHTML, /Next #1/);
});

test('renders cycle start timestamp and duration on live and history rows', () => {
  const panel = loadKaizenPanel();
  const sample = samplePanelData({ withConflict: false });
  const now = new Date();
  const pad = (n) => String(n).padStart(2, '0');
  const todayStart = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 9, 15, 7);
  const todayEnd = new Date(todayStart.getTime() + 84_000);
  const liveStart = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 8, 40, 12);

  sample.statusData.live_cycles[0].started_at = liveStart.toISOString();
  sample.projectData.cycles[1].started_at = todayStart.toISOString();
  sample.projectData.cycles[1].finished_at = todayEnd.toISOString();
  sample.projectData.cycles[1].duration_ms = 84_000;
  sample.projectData.cycles[2].started_at = todayStart.toISOString();
  sample.projectData.cycles[2].duration_ms = 450;
  // Row without timing fields should omit kz-metric-timing cleanly.
  sample.projectData.cycles.push({
    id: 'cyc-notime-1',
    status: 'discarded',
    outcome_class: 'REJECTED',
    axis: 'space',
    tokens_used: 1200,
    summary: 'Thiếu dữ liệu thời gian',
  });

  Object.assign(panel.kzState, sample, { activeTab: 'cycles' });
  panel.renderKaizenPanel();
  const html = panel.root.innerHTML;

  // Live worker rows live in the unified Đang chạy card (not inside kz-live-section)
  assert.doesNotMatch(html, /kz-live-section/);
  assert.match(html, /kz-heartbeat-line/);

  // History rows show start time, formatted duration (including escaped <1s), and tooltip
  const tabHtml = html.slice(html.indexOf('role="tabpanel"'));
  assert.match(tabHtml, /<span class="mono kz-metric-meta">780\.2K tok · 5a7aaf8<\/span>/);
  assert.match(tabHtml, new RegExp(`title="Bắt đầu: 09:15:07 ${pad(now.getDate())}/${pad(now.getMonth() + 1)}/${now.getFullYear()} · Thời lượng: 1m 24s · Kết thúc: 09:16:31`));
  assert.match(tabHtml, /09:15:07<\/time> · 1m 24s/);
  assert.match(tabHtml, /09:15:07<\/time> · &lt;1s/);
  assert.equal((tabHtml.match(/class="mono kz-metric-timing"/g) || []).length, 2);
  assert.doesNotMatch(tabHtml, /Invalid Date/);

  // Same-day vs earlier-day vs invalid formatting and duration fallback rules
  const ref = new Date(2026, 11, 15, 18, 0, 0);
  const sameDay = new Date(2026, 11, 15, 0, 5, 9).toISOString();
  const prevDay = new Date(2026, 11, 14, 23, 45, 30).toISOString();
  const prevYear = new Date(2025, 11, 31, 22, 10, 0).toISOString();
  assert.equal(panel.fmtCycleStart(sameDay, ref), '00:05:09');
  assert.equal(panel.fmtCycleStart(prevDay, ref), '14/12 23:45');
  assert.equal(panel.fmtCycleStart(prevYear, ref), '31/12/2025 22:10');
  assert.equal(panel.fmtCycleStart('not-a-date', ref), '');
  assert.equal(panel.fmtCycleStart('', ref), '');

  assert.equal(
    panel.resolveCycleDurationMs({
      duration_ms: 0,
      failure_reason: 'unexpected_exit',
      started_at: '2026-12-15T10:00:00Z',
      finished_at: '2026-12-15T10:02:05Z',
    }),
    125_000,
  );
  assert.equal(
    panel.resolveCycleDurationMs({
      duration_ms: 0,
      failure_reason: 'interrupted_restart',
      started_at: '2026-12-15T10:00:00Z',
      finished_at: '2026-12-15T18:00:00Z',
    }),
    null,
  );
  assert.equal(panel.resolveCycleDurationMs({ duration_ms: 0 }), null);
});

test('Git Sync hides manual button when synced, shows local reload label, and surfaces WIP reload defer / push errors', () => {
  const panel = loadKaizenPanel();
  const sample = samplePanelData({ withConflict: false });
  sample.statusData.git_sync = {
    has_origin: true,
    kaizen_branch: 'kaizen/live',
    main_remote_exists: true,
    main_ahead_count: 0,
    pending_exported_count: 0,
    conflict_exported_count: 0,
    auto_sync_enabled: true,
    needs_reload: false,
    dirty_runtime_count: 0,
    dirty_runtime_paths: [],
  };
  sample.statusData.deploy_coordination = {
    active: false,
    last_deployed: {
      sha: '52b9987000',
      sync_target: 'local',
      requested_by: 'safe_reload_cli',
      deployed_at: '2026-12-16T08:50:28Z',
    },
  };
  Object.assign(panel.kzState, sample);
  panel.renderKaizenPanel();
  const cleanHtml = panel.root.innerHTML;
  assert.match(cleanHtml, /main ✓/);
  assert.match(cleanHtml, /52b9987 · local reload/);
  assert.doesNotMatch(cleanHtml, /52b9987 · kaizen/);
  assert.doesNotMatch(cleanHtml, /kz-sync-merge-main-btn/);

  // Pending reload deferred by dirty runtime WIP -> shows Reload ngay secondary button + notice
  sample.statusData.git_sync.needs_reload = true;
  sample.statusData.git_sync.dirty_runtime_count = 1;
  sample.statusData.git_sync.dirty_runtime_paths = ['dashboard/cli_adapters.py'];
  panel.renderKaizenPanel();
  const wipHtml = panel.root.innerHTML;
  assert.match(wipHtml, /Chờ reload \(1 file đang sửa\)/);
  assert.match(wipHtml, /dashboard\/cli_adapters\.py/);
  assert.match(wipHtml, />Reload ngay<\/button>/);

  // Auto-push failure -> promotes button to btn-primary and renders error notice
  sample.statusData.git_sync.main_ahead_count = 2;
  sample.statusData.git_sync.last_auto_push = {
    ok: false,
    pushed: false,
    error: 'non-fast-forward rejected',
    at: '2026-12-16T09:00:00Z',
  };
  panel.renderKaizenPanel();
  const errHtml = panel.root.innerHTML;
  assert.match(errHtml, /kz-sync-bar is-err/);
  assert.match(errHtml, /non-fast-forward rejected/);
  assert.match(errHtml, /btn-primary[\s\S]*?id="kz-sync-merge-main-btn"[\s\S]*?>Thử sync lại<\/button>/);
});

test('Control Plane page unifies Kaizen into top Đang chạy card with detail button and live tokens', () => {
  const cpSource = readFileSync(new URL('../dashboard/static/control-plane-pages.js', import.meta.url), 'utf8');
  assert.doesNotMatch(cpSource, /partitionActiveRuns/);
  assert.doesNotMatch(cpSource, /cp-live-kaizen-note/);
  assert.match(cpSource, /kaizen-control\.js\?v=32/);
  const activeIdx = cpSource.indexOf('id="cp-active-runs-card"');
  const missionIdx = cpSource.indexOf('id="cp-mission-control-root"');
  const kaizenIdx = cpSource.indexOf('id="cp-kaizen-control-root"');
  assert.ok(activeIdx > 0 && missionIdx > activeIdx && kaizenIdx > missionIdx);

  const kz = loadKaizenPanel();
  const stripped = cpSource
    .replace(/^import[\s\S]*?;\s*$/gm, '')
    .replaceAll('export ', '')
    .replace(/\n\/\/ Auto-hydrate initial view[\s\S]*$/, '\n');
  const ctx = runInNewContext(stripped + '\n({ renderActiveRunsListHtml })', {
    parseTaskTitle: kz.parseTaskTitle,
    renderTaskTags: kz.renderTaskTags,
    axisBadge: kz.axisBadge,
    fmtCycleStart: kz.fmtCycleStart,
    fmtCycleTimingTitle: kz.fmtCycleTimingTitle,
    openDiffApprovalModal: () => {},
    renderAntigravityChat: () => {},
    mountMissionControl: () => {},
    stopMissionControlPolling: () => {},
    mountKaizenControl: () => {},
    stopKaizenPolling: () => {},
    openKaizenCycleDetail: () => {},
    refreshKaizenNow: () => {},
    cpApi: async () => ({ status: 200, data: { ok: true } }),
    Date, Map, Set, Number, String, Array, Object, Math,
    window: {},
    document: { getElementById: () => null, querySelectorAll: () => [], hidden: false },
  });
  const html = ctx.renderActiveRunsListHtml([
    {
      id: 'kcyc-1',
      source: 'kaizen_director',
      kind: 'kaizen',
      project_slug: 'factory',
      planning_phase: 'energy',
      execution_status: 'running',
      prompt_preview: '[Self-Audit P0] Tối ưu token budget',
      stage: 'Đang chạy kiểm thử',
      tokens_used: 10100,
      estimated_stream_tokens: 0,
      elapsed_ms: 65000,
      started_at: '2026-12-16T08:55:00Z',
      cancellable: true,
    },
    {
      id: 'chat-1',
      source: 'chat_job',
      kind: 'chat_qa',
      project_slug: 'onlydict',
      conversation_id: 'conv-1',
      execution_status: 'running',
      prompt_preview: 'Kiểm tra API login',
      stage: 'Đang đọc file',
      elapsed_ms: 5000,
      cancellable: true,
    },
  ]);
  assert.match(html, /Tối ưu token budget/);
  assert.match(html, /Self-Audit P0/);
  assert.match(html, /Energy/);
  assert.match(html, /10\.1K tok/);
  assert.match(html, /data-live-kaizen-detail="kcyc-1"/);
  assert.match(html, /data-live-cancel-kaizen="1"/);
  assert.match(html, /Kiểm tra API login/);
  assert.match(html, /data-live-open-conv="conv-1"/);
});

test('shows verified priority, reservation and escaped resource telemetry', () => {
  const panel = loadKaizenPanel();
  const sample = samplePanelData({ withConflict: false });
  Object.assign(panel.kzState, sample, { activeTab: 'system' });
  sample.statusData.director_feedback = {
    workflows: [{ workflow: 'chrome', requested_at: null, attempts: 0, queued: 0 }],
    reflection: { window: { cycles: 10, verified: 2 }, frequent: [['test', 3]] },
    findings: [{ slug: 'demo', state: 'stale' }],
    resources: [{ resource: '<demo>', decision: 'pattern_reference' }],
  };
  panel.renderKaizenPanel();
  assert.match(panel.root.innerHTML, /2\/10 vòng/);
  assert.match(panel.root.innerHTML, /Rà soát chủ động theo luồng/);
  assert.match(panel.root.innerHTML, /<td>chrome<\/td><td>Chưa rà soát<\/td>/);
  assert.match(panel.root.innerHTML, /&lt;demo&gt;/);
  assert.match(panel.root.innerHTML, /Cần kiểm tra lại/);
  panel.kzState.activeTab = 'queue';
  sample.statusData.backlog_status.scheduler_mode = 'active';
  sample.projectData.opportunities[1].priority_tier = 1;
  panel.renderKaizenPanel();
  assert.match(panel.root.innerHTML, />P1</);
});

test('Đề xuất duyệt tab renders quarantined Tier 2 proposals with filters and 1-click actions', () => {
  const panel = loadKaizenPanel();
  const sample = samplePanelData({ withConflict: false });
  sample.statusData.pending_proposals_count = 2;
  sample.statusData.proposals_counts = { pending_approval: 2, promoted: 1, rejected: 1, expired: 0, total: 4 };
  sample.statusData.active_projects = ['factory', 'onlydict', 'bottradeforex-clone'];
  sample.statusData.proposals = [
    {
      id: 'kprop_1',
      project_slug: 'onlydict',
      axis: 'energy',
      category: 'pattern_missing_fallback',
      pattern_id: 'P03_missing_fallback_chains',
      title: '[Đề xuất P03] Thêm fallback/timeout cho API dịch (onlydict)',
      rationale: 'Tránh treo luồng khi upstream gặp 429/502',
      acceptance_check: 'Mọi lời gọi API có timeout tường minh và test',
      target_paths: ['src/services/translate.ts'],
      roi_score: 1.8,
      expected_gain_pct: 14,
      estimated_tokens: 22000,
      state: 'pending_approval',
      version: 1,
    },
    {
      id: 'kprop_2',
      project_slug: 'bottradeforex-clone',
      axis: 'energy',
      category: 'pattern_silent_drop',
      pattern_id: 'P08_silent_partial_data_drops',
      title: '[Đề xuất P08] Chặn nuốt lỗi âm thầm trong batch (bottradeforex-clone)',
      rationale: 'Đếm failed_count rõ ràng',
      target_paths: ['src/worker/sync.ts'],
      roi_score: 1.9,
      expected_gain_pct: 16,
      estimated_tokens: 20000,
      state: 'rejected',
      version: 2,
      decision_actor: 'session:owner',
      decision_reason: 'Chưa cần đợt này',
    },
  ];
  Object.assign(panel.kzState, sample, {
    proposalsData: sample.statusData.proposals,
    activeTab: 'proposals',
    proposalStateFilter: 'pending_approval',
    proposalProjectFilter: 'all',
  });
  panel.renderKaizenPanel();
  const html = panel.root.innerHTML;
  assert.match(html, /Đề xuất duyệt <span class="kz-tab-count mono">2<\/span>/);
  assert.match(html, /kz-scan-projects-btn/);
  assert.match(html, /kz-prop-project-filter/);
  assert.match(html, /onlydict/);
  assert.match(html, /kz-approve-proposal-btn/);
  assert.match(html, /kz-reject-proposal-btn/);
  assert.match(html, /data-proposal-version="1"/);
  assert.doesNotMatch(html, /kprop_2/);

  // Switch to rejected filter -> shows reopen action
  panel.kzState.proposalStateFilter = 'rejected';
  panel.renderKaizenPanel();
  const rejHtml = panel.root.innerHTML;
  assert.match(rejHtml, /kprop_2/);
  assert.match(rejHtml, /kz-reopen-proposal-btn/);
});
