import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';

function dashboard(data) {
  const nodes = {};
  for (const id of ['res-intelligence-panel','res-intel-tabs','res-list','res-controls','ri-intake-status']) {
    nodes[id] = {style:{}, querySelector:()=>null, querySelectorAll:()=>[]};
  }
  const document = {addEventListener(){}, getElementById:id=>nodes[id], querySelectorAll:()=>[]};
  const source = readFileSync(new URL('../dashboard/static/resource-intelligence.js',import.meta.url),'utf8');
  const fetch = async url=>({ok:true,status:200,json:async()=>url.endsWith('/ingest') ?
    {outcome:'license_review',summary_vi:'Thiếu giấy phép'} : data});
  const api = runInNewContext(source.replaceAll('export ','')+'\nwindow.sfResourceIntel', {window:{},document,fetch});
  return {api,nodes,panel:nodes['res-intelligence-panel']};
}

const intelligence = {coverage:{checked:2,scope:3,total:2,licenses:1,analyzed:1,retries:0,overdue:0},
  preferred_adapter:'agy_local',automated:0,tasks:0,surfaces:[],cycles:[],automation_pct:null,
  reviews:[{repo:'example/demo',sha:'a'.repeat(40),decision:'screened',ai:{at:'2026-12-15',adapter:'agy_local',model:'gemini',purpose:'<img src=x>'}}]};

test('overview, nested resource tabs, history and escaped AI text',async()=>{
  const {api,nodes,panel}=dashboard({intelligence,arena_coverage:{execution_disabled:true}});
  await api.refresh();
  assert.match(panel.innerHTML,/Chưa đủ dữ liệu/);
  assert.match(panel.innerHTML,/2\/3/);
  assert.match(panel.innerHTML,/Đang khóa/);
  assert.match(panel.innerHTML,/Ưu tiên agy CLI/);
  assert.match(panel.innerHTML,/0\/16 lượt/);
  assert.equal(nodes['res-list'].style.display,'none');
  api.switchTab('registry');
  assert.ok(panel.hidden);
  assert.match(nodes['res-intel-tabs'].innerHTML,/Radar &amp; Watchlist/);
  api.switchTab('learning');
  assert.match(panel.innerHTML,/&lt;img/);
  assert.match(panel.innerHTML,/agy CLI · gemini/);
  assert.doesNotMatch(panel.innerHTML,/<img/);
  api.switchTab('history');
  assert.match(panel.innerHTML,/Chu kỳ gần nhất/);
  api.switchTab('watchlist');
  assert.ok(panel.hidden);
});

test('intake reports exclusions and links to review',async()=>{
  const {api,nodes}=dashboard({intelligence});
  await api.ingestRepo('some/tool');
  assert.match(nodes['ri-intake-status'].innerHTML,/Thiếu giấy phép/);
  assert.match(nodes['ri-intake-status'].className,/is-err/);
});

test('overview and history reflect same-day AI budget override',async()=>{
  const custom = {...intelligence, ai_daily_limit:120, ai_interval_hours:0.4,
    cycles:[{kind:'ai_budget',last_attempt:new Date().toISOString(),report:{calls:16}},
            {kind:'ai',last_attempt:new Date().toISOString(),last_success:new Date().toISOString(),report:{analyzed:12}}]};
  const {api,panel}=dashboard({intelligence:custom});
  await api.refresh();
  assert.match(panel.innerHTML,/16\/120 lượt/);
  api.switchTab('history');
  assert.match(panel.innerHTML,/Phân tích AI · 24 phút/);
});

test('drift fix modal navigates directly with draftPrompt and handles errors without hanging',async()=>{
  const classes = new Set();
  const makeNode = (extra = {}) => {
    const listeners = {};
    return {
      style: {},
      innerHTML: '',
      textContent: '',
      value: '',
      disabled: false,
      options: [],
      classList: {
        add: (c) => classes.add(c),
        remove: (c) => classes.delete(c),
        contains: (c) => classes.has(c),
      },
      addEventListener: (ev, fn) => { (listeners[ev] ||= []).push(fn); },
      dispatch: (ev, payload = {}) => (listeners[ev] || []).forEach((fn) => fn(payload)),
      querySelector: () => null,
      querySelectorAll: () => [],
      ...extra,
    };
  };
  const nodes = {
    'drift-remediate-modal': makeNode(),
    'dr-title': makeNode(),
    'dr-summary': makeNode(),
    'dr-advisories': makeNode(),
    'dr-project': makeNode({ value: 'language-extension' }),
    'dr-goal': makeNode({ value: 'Verify build' }),
    'dr-result': makeNode(),
    'dr-open-chat-btn': makeNode({ textContent: 'Mở Planning Chat để Fix' }),
    'dr-save-pb-btn': makeNode({ textContent: 'Lưu Upgrade Playbook' }),
    'dr-cancel-btn': makeNode(),
  };
  const docListeners = {};
  const document = {
    addEventListener: (ev, fn) => { (docListeners[ev] ||= []).push(fn); },
    getElementById: (id) => nodes[id] || null,
    querySelectorAll: () => [],
  };
  const navCalls = [];
  const toasts = [];
  let resolveFetch;
  let mode = 'ok';
  const fetch = (url, opts) => new Promise((resolve, reject) => {
    if (mode === 'neterr') return reject(new Error('network down'));
    resolveFetch = () => {
      if (mode === 'no_conv') {
        resolve({ ok: true, status: 200, json: async () => ({ ok: true, playbook_path: 'kb/pb.md', conversation_id: null, remediation_prompt: 'Fix it' }) });
      } else {
        resolve({ ok: true, status: 200, json: async () => ({ ok: true, playbook_path: 'kb/pb.md', conversation_id: 'conv_123', conversation_url: '/agent-chat/conv_123', remediation_prompt: 'Fix Next.js', body: JSON.parse(opts.body) }) });
      }
    };
  });
  let loadResourcesCalled = false;
  const neverResolves = new Promise(() => {});
  const win = {
    resData: {
      meta: {
        drift_alerts: [{
          id: 'nextjs',
          kind: 'security_advisory',
          name: 'Next.js',
          latest_version: '16.5.3',
          message: '4 CVE',
          advisories: [],
          affected_projects: [{ project: 'language-extension', version: '^16.5.1', patched: '16.5.2' }],
        }],
      },
      resources: [{ id: 'nextjs', name: 'Next.js', auto_metrics: { data: { npm_latest_version: '16.5.3' } } }],
    },
    projects: [{ name: 'language-extension', status: 'active' }],
    navigateTo: (page, opts) => navCalls.push({ page, opts }),
    toast: (msg, color) => toasts.push({ msg, color }),
    loadResources: () => { loadResourcesCalled = true; return neverResolves; },
    location: { href: '' },
  };
  const source = readFileSync(new URL('../dashboard/static/resource-intelligence.js', import.meta.url), 'utf8');
  const api = runInNewContext(source.replaceAll('export ', '') + '\nwindow.sfResourceIntel', {
    window: win,
    document,
    fetch,
    AbortController,
    setTimeout,
    clearTimeout,
    setInterval: () => 0,
  });
  (docListeners.DOMContentLoaded || []).forEach((fn) => fn());

  await api.openDriftFixModal({ resourceId: 'nextjs', kind: 'security_advisory', targetProject: 'language-extension' });
  assert.ok(classes.has('show'));
  assert.match(nodes['dr-project'].innerHTML, /16\.5\.3 · vá từ 16\.5\.2/);

  // In-flight disables both buttons and ignores Escape until resolved
  const pending = api.submitDriftRemediation('open_agent_chat');
  assert.equal(nodes['dr-open-chat-btn'].disabled, true);
  assert.equal(nodes['dr-save-pb-btn'].disabled, true);
  (docListeners.keydown || []).forEach((fn) => fn({ key: 'Escape' }));
  assert.ok(classes.has('show'));

  resolveFetch();
  await pending;
  assert.equal(loadResourcesCalled, true);
  assert.equal(classes.has('show'), false);
  assert.equal(nodes['dr-open-chat-btn'].disabled, false);
  assert.equal(nodes['dr-save-pb-btn'].disabled, false);
  assert.equal(navCalls.length, 1);
  assert.equal(navCalls[0].page, 'dashboard');
  assert.equal(navCalls[0].opts.convId, 'conv_123');
  assert.equal(navCalls[0].opts.draftPrompt, 'Fix Next.js');

  // Missing conversation_id shows warning instead of silently omitting chat link
  mode = 'no_conv';
  await api.openDriftFixModal({ resourceId: 'nextjs', kind: 'security_advisory', targetProject: 'language-extension' });
  const pendingNoConv = api.submitDriftRemediation('open_agent_chat');
  resolveFetch();
  await pendingNoConv;
  assert.match(nodes['dr-result'].innerHTML, /chưa tạo được Planning Chat/);
  assert.equal(nodes['dr-result'].style.borderLeftColor, 'var(--yellow)');

  // Network error is caught, reported, and modal can still close via Escape
  mode = 'neterr';
  await api.submitDriftRemediation('open_agent_chat');
  assert.match(nodes['dr-result'].innerHTML, /network down/);
  assert.equal(nodes['dr-open-chat-btn'].disabled, false);
  (docListeners.keydown || []).forEach((fn) => fn({ key: 'Escape' }));
  assert.equal(classes.has('show'), false);

  // agent-chat.js exposes playbook card, legacy kickoff banner, ready hint, and initialDraft handoff
  const chatJs = readFileSync(new URL('../dashboard/static/agent-chat.js', import.meta.url), 'utf8');
  for (const token of ['initialDraft', 'ag-playbook-card', 'ag-kickoff-banner', 'data-kickoff-run', 'data-kickoff-edit', 'ag-kickoff-ready-hint', 'kickoff_prompt']) {
    assert.ok(chatJs.includes(token), `Missing expected token in agent-chat.js: ${token}`);
  }
});

if (process.env.RI_TEST_PAYLOAD) test('render live dashboard payload',async()=>{
  const data=JSON.parse(readFileSync(process.env.RI_TEST_PAYLOAD,'utf8'));
  const {api,panel}=dashboard(data);
  await api.refresh();
  assert.ok(panel.innerHTML.includes('Sàng lọc từ xa'));
  api.switchTab('learning');
  assert.ok(panel.innerHTML.includes(data.intelligence.reviews[0].repo));
  api.switchTab('history');
  assert.match(panel.innerHTML,/Phân tích AI/);
});

test('matches, unmet demand and history escape remote details',async()=>{
  const data = {...intelligence, demand:[{slot_key:'<unsafe-slot>',requests:7,gaps:3}],
    history:[{kind:'screen',started_at:'2026-12-18',finished_at:'2026-12-18',succeeded:1,report:{result:'<unsafe-report>'}}],
    surfaces:[{surface:'director',matched:6,adopted:4,matched_verified:3,automated:2}]};
  const {api,panel} = dashboard({intelligence:data});
  await api.refresh();
  assert.match(panel.innerHTML,/Dùng đúng gợi ý/);
  assert.match(panel.innerHTML,/&lt;unsafe-slot&gt;/);
  assert.doesNotMatch(panel.innerHTML,/Mục tiêu 99%/);
  api.switchTab('history');
  assert.match(panel.innerHTML,/&lt;unsafe-report&gt;/);
  assert.doesNotMatch(panel.innerHTML,/<unsafe-report>/);
});

test('component findings stay separate, escaped and pinned to the reviewed commit', async () => {
  const row = intelligence.reviews[0];
  const ai = {...row.ai, version:2, sha:row.sha, samples:['core/loop.py','../fake.py'], eligible_files:57,
    reviewed_lines:4271, proposed:12, calls:8, components:['adapt','study','avoid'].map((decision,i) => ({
      decision, path:'core/loop.py', line:73+i, mechanism:'<script>no</script>', application:'<a href=x>',
      reason:'a & b', test:'expect <img>', url:'https://bad.invalid/'
    }))};
  ai.components.push({...ai.components[0], path:'../fake.py'}, {...ai.components[0], line:-1});
  ai.components[0].crosscheck = {path:'core/loop.py',line:114};
  ai.components[1].crosscheck = {path:'../fake.py',line:117};
  const fixture = {intelligence:{...intelligence, reviews:[{...row,ai}],
    cycles:[{kind:'ai_budget', last_attempt:new Date().toISOString(), report:{calls:35,source_calls:30}}]}};
  const {api,panel,nodes} = dashboard(fixture);
  nodes['ri-component-detail'] = {dataset:{repoUrl:'https://github.com/Example/DEMO.git'}, querySelector:()=>null};
  nodes['res-tab-blueprints'] = {style:{}};
  fixture.blueprints = [{repo_full_name:'example/demo'}];
  await api.refresh();
  assert.match(nodes['ri-component-detail'].innerHTML,/1 đáng áp dụng · 1 cần nghiên cứu · 1 nên tránh/);
  assert.doesNotMatch(nodes['ri-component-detail'].innerHTML,/<script>|<img|bad\.invalid|fake\.py/);
  api.switchTab('blueprints');
  assert.match(nodes['res-tab-blueprints'].innerHTML,/core\/loop.py:73/);
  api.switchTab('overview');
  assert.match(panel.innerHTML,/5\/16 lượt/);
  assert.match(panel.innerHTML,/30 lượt/);
  api.switchTab('learning');
  for (const label of ['Đáng áp dụng (1)','Cần nghiên cứu (1)','Nên tránh (1)','2/57 tệp','Giữ 3/12','chưa chạy kiểm thử']) {
    assert.ok(panel.innerHTML.includes(label),label);
  }
  assert.ok(panel.innerHTML.includes('https://github.com/example/demo/blob/'+row.sha+'/core/loop.py#L73'));
  assert.ok(panel.innerHTML.includes('core/loop.py#L114'));
  assert.match(panel.innerHTML,/&lt;script&gt;/);
  assert.doesNotMatch(panel.innerHTML,/<script>|<img|bad\.invalid|fake\.py|#L-1/);
  ai.sha = 'b'.repeat(40);
  await api.refresh();
  assert.doesNotMatch(panel.innerHTML,/core\/loop|Đáng áp dụng/);
});

test('compares local operations and separates Docker reports from adoption',async()=>{
  const supply={docker_trials:true,
    trial_prefilter_excluded:{no_tests_detected:8},
    actions:{metrics:{operation:'latency',ready:2,providers:[{provider:'python',ready:true,uses:3,failures:0}]}},
    requests:[{slot_key:'queue',pending:true,result:{errors:1}}],
    trials:[{repo:'<img src=x>',sha:'123456789abcdef',verdict:'needs_adapter',report:{}}],
    comparisons:[{slot_key:'metrics',provider:'sqlite',reference:'python',cases:2,correct:2,
      reference_ms:1, provider_ms:2,reference_tokens_est:3,provider_tokens_est:3}]};
  const {api,panel}=dashboard({intelligence:{...intelligence,supply},arena_coverage:{execution_disabled:true}});
  await api.refresh();
  assert.match(panel.innerHTML,/Docker cách ly/);
  assert.match(panel.innerHTML,/Loại sớm trước khi tải Docker: no_tests_detected 8/);
  assert.match(panel.innerHTML,/2\/2/);
  assert.match(panel.innerHTML,/needs_adapter/);
  assert.match(panel.innerHTML,/sqlite/);
  assert.match(panel.innerHTML,/&lt;img/);
  assert.doesNotMatch(panel.innerHTML,/<img|Đang khóa chạy/);
});

test('overview renders registry provenance summary aligned with catalog view', async () => {
  const rp = {
    all: { total: 45, observed: 32, recorded_evidence: 4, inferred_fit: 3, catalog_only: 6, no_usage_evidence: 9, benchmarked: 0, unverified_trials: 1 },
    high_leverage: { total: 32, observed: 20, recorded_evidence: 3, inferred_fit: 3, catalog_only: 6, no_usage_evidence: 9, benchmarked: 0, unverified_trials: 1 },
    baseline_count: 13,
    scan_target_count: 20,
  };
  const { api, panel } = dashboard({ intelligence, registry_provenance: rp });
  await api.refresh();
  assert.match(panel.innerHTML, /32\/45 tài nguyên/);
  assert.match(panel.innerHTML, /ẩn 13 stack căn bản/);
  assert.match(panel.innerHTML, /Quét 20 projects/);
  assert.match(panel.innerHTML, /Scanner 20/);
  assert.match(panel.innerHTML, /Ghi nhận 3/);
  assert.match(panel.innerHTML, /Chưa dùng 9/);
  assert.match(panel.innerHTML, /Benchmark xác minh 0/);
  assert.match(panel.innerHTML, /1 trial thiếu duration_ms/);
});

test('slots tab renders server active_champion and surfaces blocked primary honestly', async () => {
  const slotMatrix = [
    {
      slot_key: 'agent-skills-orchestration',
      display_name: 'Agent Skills & Orchestration',
      axis_focus: 'time',
      primary: { resource_id: 'DietrichGebert/ponytail', arena_score: 92, available: false, evidence_status: 'needs_benchmark', install_path: '' },
      preferred: { resource_id: 'softwarefactory/context-compiler-v3', arena_score: 72, available: true, evidence_status: 'configured', install_path: 'dashboard/control_plane/context_compiler.py' },
      active_champion: { resource_id: 'softwarefactory/context-compiler-v3', arena_score: 72, available: true, evidence_status: 'configured', install_path: 'dashboard/control_plane/context_compiler.py' },
      active_reason: 'fallback_due_to_unavailable_primary',
      blocked_primary: { resource_id: 'DietrichGebert/ponytail', arena_score: 92, available: false, evidence_status: 'needs_benchmark' },
      fallbacks: [{ resource_id: 'softwarefactory/context-compiler-v3', arena_score: 72, available: true, evidence_status: 'configured' }],
      retired_count: 0,
    },
  ];
  const { api, nodes } = dashboard({ intelligence, slot_matrix: slotMatrix });
  nodes['res-tab-slots'] = { style: {}, innerHTML: '' };
  await api.refresh();
  api.switchTab('slots');
  const html = nodes['res-tab-slots'].innerHTML;
  assert.match(html, /softwarefactory\/context-compiler-v3/);
  assert.match(html, /72\.0/);
  assert.match(html, /Đang dùng dự phòng \(primary tạm chặn\)/);
  assert.match(html, /Primary tạm chặn: DietrichGebert\/ponytail \(needs_benchmark\)/);
  assert.doesNotMatch(html, /92\.0/);
  assert.equal(api.getSlotForResource({ id: 'context-compiler-v3', url: '' }), 'agent-skills-orchestration');
  assert.equal(api.getSlotForResource({ id: 'ponytail', url: '' }), null);
});

test('resource-catalog renders unified provenance filters, score breakdown, detail, and universal compare picker', async () => {
  const nodes = {};
  for (const id of ['res-watcher-bar', 'res-filters', 'res-list', 'res-controls', 'res-detail', 'res-compare', 'nav-res-count']) {
    nodes[id] = { style: {}, innerHTML: '', textContent: '', value: '' };
  }
  const document = {
    getElementById: (id) => nodes[id] || null,
    querySelectorAll: () => [],
  };
  const comparePayload = {
    resources: [
      {
        id: 'obs-tool',
        name: 'Observed Tool',
        type: 'tool',
        verdict: 'essential',
        combined_score: 8.7,
        auto_metrics: { auto_score: 9.0, data: { stars: 1200 } },
        auto_experience: { experience_score: 8.5, usage_spread: 2, projects_list: ['onlydict', 'factory'] },
        evidence: { usage_status: 'observed', score_basis: 'combined_evidence', observed_projects: ['factory', 'onlydict'], recorded_projects: [], inferred_projects: [], benchmark: { status: 'winner', runs: 1, wins: 1, unverified_runs: 0 } },
        trial_eligible: true,
        trial_block_reason: '',
      },
      {
        id: 'blocked-skill',
        name: 'Blocked Skill',
        type: 'agent-skill',
        verdict: 'needs_benchmark',
        combined_score: 9.3,
        auto_metrics: { auto_score: 9.4, data: { stars: 900 } },
        experience: { experience_score: 9.2 },
        evidence: { usage_status: 'recorded_evidence', score_basis: 'combined_evidence', observed_projects: [], recorded_projects: ['factory-capability-slots'], inferred_projects: [], benchmark: { status: 'recorded_unverified', runs: 0, wins: 0, unverified_runs: 1 } },
        trial_eligible: false,
        trial_block_reason: 'Không thể áp dụng tài nguyên (needs_benchmark).',
      },
    ],
    trials: [
      { id: 't1', date: '2026-12-19', task: 'Bench A', winner_id: 'obs-tool', verified: true, contenders: [{ id: 'obs-tool', duration_ms: 10 }, { id: 'other', duration_ms: 20 }], notes: 'ok' },
      { id: 't2', date: '2026-12-12', task: 'Arena B', winner_id: 'blocked-skill', verified: false, contenders: [{ id: 'blocked-skill' }, { id: 'other' }], notes: 'missing ms' },
    ],
  };
  const win = {
    api: async (url) => {
      if (url.startsWith('/api/resources/compare')) return comparePayload;
      return { ok: true };
    },
    toast: () => {},
  };
  const source = readFileSync(new URL('../dashboard/static/resource-catalog.js', import.meta.url), 'utf8');
  const catalog = runInNewContext(source + '\nwindow.sfResourceCatalog', { window: win, document, setTimeout, clearTimeout });

  catalog.setResData({
    meta: {
      total: 5,
      filtered: 4,
      baseline_count: 1,
      has_auto_score: 3,
      scan_target_count: 20,
      last_scan: { projects_scanned: 20 },
      types: { tool: 1, 'agent-skill': 1, blueprint: 1, reference: 1 },
      verdicts: { essential: 1, needs_benchmark: 1, not_tested: 2 },
      provenance: { view: { total: 4, observed: 1, recorded_evidence: 1, inferred_fit: 1, catalog_only: 1, no_usage_evidence: 2, benchmarked: 1, unverified_trials: 1 } },
    },
    resources: [
      {
        ...comparePayload.resources[0],
        deep_summary: { applicable_projects: [{ project: 'onlydict', status: 'active' }, { project: 'speaklab', status: 'paused' }] },
        auto_pickable: true,
      },
      {
        ...comparePayload.resources[1],
        auto_pickable: false,
      },
      {
        id: 'fit-bp',
        name: 'Fit Blueprint',
        type: 'blueprint',
        verdict: 'not_tested',
        auto_metrics: { auto_score: 7.7, data: {} },
        deep_summary: { applicable_projects: [{ project: 'factory', status: 'active' }] },
        evidence: { usage_status: 'inferred_fit', score_basis: 'ecosystem_only', observed_projects: [], recorded_projects: [], inferred_projects: ['factory'], benchmark: { status: 'not_run', runs: 0, wins: 0, unverified_runs: 0 } },
        auto_pickable: false,
      },
      {
        id: 'unscored-ref',
        name: 'Bare Ref',
        type: 'reference',
        verdict: 'not_tested',
        evidence: { usage_status: 'catalog_only', score_basis: 'unscored', observed_projects: [], recorded_projects: [], inferred_projects: [], benchmark: { status: 'not_run', runs: 0, wins: 0, unverified_runs: 0 } },
        auto_pickable: false,
      },
    ],
  });

  catalog.renderResources();
  assert.match(nodes['res-watcher-bar'].innerHTML, /Catalog 4\/5/);
  assert.match(nodes['res-watcher-bar'].innerHTML, /Scanner 1/);
  assert.match(nodes['res-watcher-bar'].innerHTML, /Ghi nhận 1/);
  assert.match(nodes['res-watcher-bar'].innerHTML, /Chưa dùng 2/);
  assert.match(nodes['res-watcher-bar'].innerHTML, /Benchmark 1/);
  assert.match(nodes['res-filters'].innerHTML, /Blueprints <span class="mono">1<\/span>/);
  assert.match(nodes['res-filters'].innerHTML, /Ghi nhận <span class="mono">1<\/span>/);
  assert.match(nodes['res-filters'].innerHTML, /Chưa dùng <span class="mono">2<\/span>/);
  // Table shows manual score for Blocked Skill, Ecosystem only for Fit Blueprint, and omits already-observed 'onlydict' from Fit suy luận
  assert.match(nodes['res-list'].innerHTML, /Auto 9\.4 · Thủ công 9\.2/);
  assert.match(nodes['res-list'].innerHTML, /Hệ sinh thái · Auto 7\.7/);
  assert.match(nodes['res-list'].innerHTML, /Trial chưa xác minh/);
  assert.match(nodes['res-list'].innerHTML, /Benchmark xác minh/);
  assert.match(nodes['res-list'].innerHTML, /Fit suy luận:.*speaklab/);
  assert.doesNotMatch(nodes['res-list'].innerHTML, /Fit suy luận:[^>]*onlydict/);

  // Filter chips partition rows accurately
  catalog.filterRes('usage:no_usage');
  assert.match(nodes['res-list'].innerHTML, /Fit Blueprint/);
  assert.match(nodes['res-list'].innerHTML, /Bare Ref/);
  assert.doesNotMatch(nodes['res-list'].innerHTML, /Blocked Skill/);
  assert.doesNotMatch(nodes['res-list'].innerHTML, /Observed Tool/);

  // Detail view handles unscored, auto_pickable=false, and exposes universal compare option
  await catalog.showResDetail('unscored-ref');
  assert.match(nodes['res-detail'].innerHTML, /Chưa có điểm/);
  assert.match(nodes['res-detail'].innerHTML, /Không tự đưa vào AI Auto-Select/);
  assert.match(nodes['res-detail'].innerHTML, /open-custom-compare/);

  // Universal compare starts gracefully with 1 contender, then shows matrix + server block reason with 2
  catalog.openCustomCompare('obs-tool');
  assert.match(nodes['res-compare'].innerHTML, /Chọn ít nhất <strong>2 tài nguyên<\/strong>/);
  nodes['cmp-add-select'] = { value: 'blocked-skill' };
  catalog.addCompareContender();
  await new Promise((r) => setTimeout(r, 5));
  assert.match(nodes['res-compare'].innerHTML, /Điều kiện ghi nhận Trial/);
  assert.match(nodes['res-compare'].innerHTML, /Không thể chốt Winner/);
  assert.match(nodes['res-compare'].innerHTML, /Benchmark xác minh/);
  assert.match(nodes['res-compare'].innerHTML, /Thiếu duration_ms xác minh/);
});

test('v2 health banner, project labs, batch screen and goal finder escape untrusted data', async () => {
  const nodes = {};
  for (const id of [
    'res-intelligence-panel', 'res-intel-tabs', 'res-list', 'res-controls',
    'ri-intake-status', 'ri-health-banner', 'res-tab-labs', 'ri-batch-results',
    'ri-goal-results', 'ri-intake-project', 'res-tab-slots', 'res-tab-blueprints', 'res-tab-radar',
  ]) {
    nodes[id] = { style: {}, innerHTML: '', value: '', querySelector: () => null, querySelectorAll: () => [] };
  }
  const document = { addEventListener() {}, getElementById: (id) => nodes[id] || null, querySelectorAll: () => [] };
  const source = readFileSync(new URL('../dashboard/static/resource-intelligence.js', import.meta.url), 'utf8');
  const intelPayload = {
    intelligence: {
      ...intelligence,
      deploy_barrier: { status: 'failed<img onerror=1>', cycles_paused: true, recovery_required: true, retry_count: 3, last_error: 'dirty<script>' },
      artifact_integrity: { ok: false, artifacts: { ai_tooling_index: { ok: false, status: 'digest_mismatch' } } },
    },
    project_labs: {
      total: 1,
      items: [{
        project_slug: 'content-factory',
        lab_slug: 'vieneu-tts',
        category: 'tts',
        lab_status: 'adopted',
        canonical_repo: 'pnnbao97/VieNeu-TTS',
        pinned_sha: 'a'.repeat(40),
        pin_drift_status: 'behind_head',
        head_decision: 'license_review',
        head_sha: 'b'.repeat(40),
        license_triage: { spdx_id: 'MIT', requires_human_review: true, non_commercial_signal: true },
        host_fit: { apple_silicon_fit: 'explicit_arm64_signal', automation_mode: 'headless_cli_signal' },
        notes_sanitized: '<b>note</b>',
      }],
    },
  };
  const fetch = async (url) => {
    if (url.startsWith('/api/resources/labs')) {
      return { ok: true, status: 200, json: async () => ({ ok: true, ...intelPayload.project_labs }) };
    }
    if (url.endsWith('/api/resources/ingest-batch')) {
      return {
        ok: true, status: 200,
        json: async () => ({
          ok: true, total: 2, succeeded: 1, failed: 1, quota_deferred: 1,
          items: [
            { repo: 'Blaizzy/mlx-audio', ok: true, policy_state: 'study_only', license_triage: { spdx_id: 'MIT', requires_human_review: false }, host_fit: { apple_silicon_fit: 'explicit_arm64_signal' }, summary_vi: 'OK <svg>' },
            { repo: 'acme/deferred', ok: false, status: 'quota_deferred', error: 'Quota floor' },
          ],
        }),
      };
    }
    if (url.endsWith('/api/resources/scout/goal')) {
      return {
        ok: true, status: 200,
        json: async () => ({
          ok: true,
          normalized_query: 'tts mlx stars:>50',
          project_lab_matches: intelPayload.project_labs.items,
          local_recommendations: [],
          github_candidates: [{ repo_full_name: 'Blaizzy/mlx-audio', repo_url: 'https://github.com/Blaizzy/mlx-audio', stars: 4200, description: 'MLX audio <script>', pre_audit: { license_triage: { spdx_id: 'MIT', requires_human_review: false }, host_fit: { apple_silicon_fit: 'explicit_arm64_signal' } } }],
        }),
      };
    }
    return { ok: true, status: 200, json: async () => intelPayload };
  };
  const api = runInNewContext(source.replaceAll('export ', '') + '\nwindow.sfResourceIntel', {
    window: { projects: [{ name: 'content-factory', status: 'active' }] },
    document,
    fetch,
    URLSearchParams,
  });

  await api.refresh();
  assert.equal(nodes['ri-health-banner'].style.display, 'block');
  assert.match(nodes['ri-health-banner'].innerHTML, /failed&lt;img onerror=1&gt;/);
  assert.match(nodes['ri-health-banner'].innerHTML, /dirty&lt;script&gt;/);
  assert.match(nodes['ri-health-banner'].innerHTML, /digest_mismatch/);
  assert.doesNotMatch(nodes['ri-health-banner'].innerHTML, /<script>|<img/);

  api.switchTab('labs');
  assert.match(nodes['res-tab-labs'].innerHTML, /pnnbao97\/VieNeu-TTS/);
  assert.match(nodes['res-tab-labs'].innerHTML, /pin cũ hơn HEAD/);
  assert.match(nodes['res-tab-labs'].innerHTML, /M4 arm64/);
  assert.match(nodes['res-tab-labs'].innerHTML, /&lt;b&gt;note&lt;\/b&gt;/);

  await api.ingestBatchRepos('Blaizzy/mlx-audio\nacme/deferred', { projectSlug: 'content-factory', idempotencyKey: 'k1' });
  assert.match(nodes['ri-batch-results'].innerHTML, /Blaizzy\/mlx-audio/);
  assert.match(nodes['ri-batch-results'].innerHTML, /Quota deferred: 1/);
  assert.doesNotMatch(nodes['ri-batch-results'].innerHTML, /<svg>/);

  await api.searchByGoal('local TTS apple silicon', { projectSlug: 'content-factory' });
  assert.match(nodes['ri-goal-results'].innerHTML, /vieneu-tts/);
  assert.match(nodes['ri-goal-results'].innerHTML, /Blaizzy\/mlx-audio/);
  assert.doesNotMatch(nodes['ri-goal-results'].innerHTML, /<script>/);
});
