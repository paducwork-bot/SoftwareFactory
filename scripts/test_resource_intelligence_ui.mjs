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
    actions:{metrics:{operation:'latency',ready:2,providers:[{provider:'python',ready:true,uses:3,failures:0}]}},
    requests:[{slot_key:'queue',pending:true,result:{errors:1}}],
    trials:[{repo:'<img src=x>',sha:'123456789abcdef',verdict:'needs_adapter',report:{}}],
    comparisons:[{slot_key:'metrics',provider:'sqlite',reference:'python',cases:2,correct:2,
      reference_ms:1, provider_ms:2,reference_tokens_est:3,provider_tokens_est:3}]};
  const {api,panel}=dashboard({intelligence:{...intelligence,supply},arena_coverage:{execution_disabled:true}});
  await api.refresh();
  assert.match(panel.innerHTML,/Docker cách ly/);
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
