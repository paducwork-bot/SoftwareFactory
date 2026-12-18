import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';
import { apiJson as mcApi } from '../dashboard/static/api-json.js';

function missionPanel(t) {
  const source = readFileSync(new URL('../dashboard/static/mission-control.js', import.meta.url), 'utf8');
  const missions = ['one', 'two'].map(id => ({ id, title: 'Mission ' + id, status: 'running' }));
  const root = { isConnected: true, querySelector: () => null, querySelectorAll: () => [] };
  const response = data => ({ status: 200, json: async () => ({ ok: true, ...data }) });
  const requests = [];
  const fetch = async url => {
    if (url.endsWith('playbooks')) return response({ playbooks: [] });
    if (url.includes('?limit=')) return response({ missions });
    // Resolve in arbitrary order, even if the browser already received an abort.
    return new Promise(resolve => requests.push(() => {
      const mission = missions.find(m => url.endsWith('/' + m.id));
      resolve(response({ mission }));
    }));
  };
  t.mock.method(globalThis, 'fetch', fetch);
  const script = source.replace(/^import .*api-json\.js.*$/m, '');
  const panel = runInNewContext(script.replaceAll('export ', '') +
    '\n({ state, refreshMissionData, stopMissionControlPolling, renderSelectedMissionHtml, renderLauncherHtml, renderPreflightBannerHtml, renderTabObligationsHtml, renderTabTimelineHtml, renderTabOverviewHtml })',
    { mcApi, AbortController, clearTimeout });
  panel.state.rootEl = root;
  return { ...panel, root, requests };
}

test('slow detail response cannot replace the currently selected mission', async t => {
  const panel = missionPanel(t);
  const first = panel.refreshMissionData();
  await new Promise(setImmediate);
  panel.state.selectedMissionId = 'two';
  const second = panel.refreshMissionData();
  await new Promise(setImmediate);
  panel.requests[1]();
  await second;
  panel.requests[0]();
  await first;
  assert.equal(panel.state.selectedDetail.mission.id, 'two');
  assert.match(panel.root.innerHTML, /<h3>Mission two<\/h3>/);
});

test('leaving the page discards pending reads', async t => {
  const panel = missionPanel(t);
  const pending = panel.refreshMissionData();
  await new Promise(setImmediate);
  panel.stopMissionControlPolling();
  panel.requests[0]();
  await pending;
  assert.equal(panel.root.innerHTML, undefined);
});

test('controls match mission state', t => {
  const panel = missionPanel(t);
  for (const status of ['paused', 'failed', 'completed', 'cancelled', 'running']) {
    panel.state.selectedDetail = { mission: { status } };
    const html = panel.renderSelectedMissionHtml();
    assert.equal(html.includes('id="mc-act-step"'), status === 'running');
    assert.equal(html.includes('id="mc-act-preflight"'), status === 'running');
    assert.equal(html.includes('id="mc-act-resume"'), status === 'paused');
  }
});

test('project AI is opt-in and displays measured responses with escaped Docker errors', t => {
  const panel = missionPanel(t);
  assert.doesNotMatch(panel.renderLauncherHtml(), /id="mc-project-ai"/);
  panel.state.supportsProjectAI = true;
  assert.match(panel.renderLauncherHtml(), /id="mc-project-ai" type="checkbox" \/>/);
  const html = panel.renderTabOverviewHtml({
    mission: { config: { project_ai: true }, summary: { docker_probe: { passed: false, reason: '<img>' } } },
    iterations: [{ status: 'rejected', artifacts: { checks: { ai_calls: 2 } } }]
  });
  assert.match(html, /2 phản hồi qua Factory/);
  assert.doesNotMatch(html, /<img>/);
});

test('resume offers 100 more rounds only after exhausting a batch', t => {
  const panel = missionPanel(t);
  const mission = { status: 'paused', current_phase: 'build_loop', iteration_count: 199, max_iterations: 200 };
  panel.state.selectedDetail = { mission };
  const showsExtension = () => panel.renderSelectedMissionHtml().includes('Tiếp tục (+100 vòng)');
  assert.equal(showsExtension(), false);
  mission.iteration_count = 200;
  assert.equal(showsExtension(), true);
  mission.current_phase = 'consensus_gate';
  assert.equal(showsExtension(), false);
  mission.current_phase = 'verify_compare';
  panel.state.selectedDetail.iterations = [{ status: 'verifying' }];
  assert.equal(showsExtension(), false);
});

test('launcher auto-collapses when missions exist and omits dead playbook brochure cards', t => {
  const panel = missionPanel(t);
  panel.state.playbooks = [
    { key: 'website-reverse-engineer', name: 'Website Reverse Engineer', status: 'active', description: 'brochure' },
    { key: 'custom', name: 'Custom Extensible', status: 'planned', description: 'planned slot' },
  ];
  // Empty state: form expanded, options tucked inside details, zero playbook cards
  panel.state.missions = [];
  const openHtml = panel.renderLauncherHtml();
  assert.match(openHtml, /id="mc-create-form"/);
  assert.match(openHtml, /class="mc-adv-opts"/);
  assert.doesNotMatch(openHtml, /mc-playbook-card/);
  assert.doesNotMatch(openHtml, /Custom Extensible/);

  // Existing missions: auto-collapsed into compact bar with + Mission mới toggle
  panel.state.missions = [{ id: 'm1', title: 'M1', status: 'running' }];
  const collapsedHtml = panel.renderLauncherHtml();
  assert.doesNotMatch(collapsedHtml, /id="mc-create-form"/);
  assert.match(collapsedHtml, /id="mc-toggle-launcher"/);
});

test('hides all-clear preflight banner and deduplicates blackbox login button', t => {
  const panel = missionPanel(t);
  // All auto-satisfied: no preflight box rendered
  panel.state.selectedDetail = {
    mission: { id: 'm1', title: 'M1', status: 'running' },
    resource_requests: [{ id: 'r1', severity: 'blocking', status: 'auto_satisfied', title: 'Chrome CDP' }],
  };
  assert.equal(panel.renderPreflightBannerHtml(panel.state.selectedDetail), '');
  assert.match(panel.renderSelectedMissionHtml(), /id="mc-act-blackbox-login"/);

  // Pending chrome_login request: banner shows Blackbox button, header suppresses duplicate
  panel.state.selectedDetail = {
    mission: { id: 'm1', title: 'M1', status: 'awaiting_resources' },
    resource_requests: [{ id: 'r2', kind: 'chrome_login', severity: 'blocking', status: 'pending', title: 'Login required' }],
  };
  const html = panel.renderSelectedMissionHtml();
  assert.match(html, /data-mc-blackbox-login=/);
  assert.doesNotMatch(html, /id="mc-act-blackbox-login"/);
});

test('a saved rehearsal has a distinct label and pinned references', t => {
  const panel = missionPanel(t);
  const plan = { mode:'isolated_replay', candidates:[{repo:'org/tool', sha:'a'.repeat(40),
    license:'MIT', reference_for:'tracking', decision:'reference'}], fixture:{http:{passed:true,cases:4}} };
  const html = panel.renderTabOverviewHtml({mission:{status:'completed'},backend_replay:plan});
  assert.match(html,/chưa áp dụng vào dự án/);
  assert.match(html,/github.com\/org\/tool\/tree\/a{40}/);
  assert.match(html,/4 ca đạt/);
  assert.doesNotMatch(html,/Đã tích hợp/);
});

test('backend strategy and escaped repository evidence appear on Mission Control', t => {
  const panel = missionPanel(t);
  assert.match(panel.renderLauncherHtml(), /mc-backend-strategy/);
  const plan = { candidates: [{repo: '<bad>', reason: 'license_not_allowed'}],
    selected: [{repo:'org/module', sha:'a'.repeat(40), license:'MIT', score:85, integrated:true}] };
  panel.state.selectedDetail = {mission: { status:'running', summary:{ backend_reuse:plan } }};
  const html = panel.renderSelectedMissionHtml();
  assert.match(html, /org\/module@aaaaaaaa/);
  assert.match(html, /Đã tích hợp/);
  assert.match(html, /license_not_allowed/);
  assert.doesNotMatch(html, /<bad>/);
});

test('Docker service evidence includes routes, DB columns and trial switch', t => {
  const panel = missionPanel(t);
  assert.match(panel.renderLauncherHtml(), /mc-docker-trials/);
  assert.match(panel.renderLauncherHtml(), /mc-evaluate-updates/);
  const plan = { estimate:{build:11,reuse:6}, covered_count:1, required_count:2, selected: [{ repo:'org/orders', sha:'a'.repeat(40), license:'MIT', score:92,
    service:{postgres:true,redis:true}, replay:{passed:true}, benchmarks:[{cases:3,rollback_verified:true,routes:['POST /orders 201'],columns:['orders.sku']}] }] };
  panel.state.selectedDetail = {mission: {status:'running', summary:{backend_reuse:plan}}};
  const html = panel.renderSelectedMissionHtml();
  assert.match(html, /Node \+ PostgreSQL/);
  assert.match(html, /POST \/orders 201/);
  assert.match(html, /Redis/);
  assert.match(html, /Đã kiểm thử lại adapter/);
  assert.match(html, /Đã thử migration và hoàn tác/);
  assert.match(html, /Tích hợp 6/);
  assert.match(html, /orders.sku/);
});

test('backend competition shows effort, cache and trial evidence without rendering repository HTML', t => {
  const panel = missionPanel(t);
  const plan = {selected:[], strategy:'hybrid',trials:2,skipped:1,cache_hits:3,required_count:2,
    strategies:{hybrid:{effort:6,covered:1}}, capabilities:{'api:items':'<untrusted>'},
    candidates:[{repo:'<script>',role:'fallback',rank_score:89,trial_ms:350,file_count:3}]};
  panel.state.selectedDetail = {mission:{status:'running',summary:{backend_reuse:plan}}};
  const html = panel.renderSelectedMissionHtml();
  assert.match(html,/3 lượt dùng lại kết quả/);
  assert.match(html,/Dự phòng/);
  assert.match(html,/Xếp hạng 89/);
  assert.doesNotMatch(html,/<untrusted>|<script>/);
});

test('scores show latest and peak with an explicit warning on unconfirmed results', t => {
  const panel = missionPanel(t);
  const detail = { mission: { current_overall_parity: 97.12, best_overall_parity: 99.9 },
    iterations: [{ status: 'rejected', iteration_number: 200, e2e_passed: 0, e2e_total: 3 }],
    obligations: [{ status: 'verified', verified_by_iteration: 198, mobile_score_pct: 86.86,
      best_mobile_score_pct: 99.1, round_e2e_passed: 0, round_e2e_total: 3 }] };
  const html = panel.renderTabOverviewHtml(detail);
  assert.match(html, /97\.12%/);
  assert.match(html, /99\.90%/);
  assert.match(html, /E2E 0\/3.*chưa được xác nhận/);
  const ledger = panel.renderTabObligationsHtml(detail);
  assert.match(ledger, /86\.86%.*99\.10%/);
  assert.match(ledger, /E2E 0\/3/);
  assert.match(ledger, /#198/);
});

test('timeline explains test selection and escapes diagnostic data', t => {
  const panel = missionPanel(t);
  const checks = { strategy: 'diagnose', unit_test_scope: 'affected', selected_test_files: 28,
    unit_test_status: '<img>', growth: { effective_loc: 30, duplicate_lines_est: 4,
      dependency_count: 1, dev_dependency_count: 0, review: true } };
  const html = panel.renderTabTimelineHtml({ iterations: [{ artifacts: { checks } }] });
  assert.match(html, /Tái hiện lỗi lặp.*28 tệp liên quan.*\+4 dòng trùng.*Cần rà soát/);
  assert.doesNotMatch(html, /<img>/);
});

test('backend status distinguishes API evidence, pending consent and JSON shape', t => {
  const panel = missionPanel(t);
  const html = panel.renderTabOverviewHtml({
    mission: { summary: {} }, iterations: [{ status: 'rejected', artifacts: { checks: {
      probes: {tracking: 'pass', social_oauth: 'needs_auth', ai_turn: 'pass'},
      flow_passed: {tracking: true}, response_contracts: {'/api/catalog': 'pass', '/api/<img>': '<svg>'}
    } } }]
  });
  for (const text of ['Đã xác minh', 'Chờ cấp quyền', 'chờ nghiệm thu', 'Đúng cấu trúc JSON']) {
    assert.ok(html.includes(text));
  }
  assert.doesNotMatch(html, /<img>|<svg>/);
});

test('authenticated product still needs a fresh identity test', t => {
  const panel = missionPanel(t);
  const overview = identity => panel.renderTabOverviewHtml({
    mission: {summary: {backend_flows: ['tracking'], blackbox_auth: {authenticated: true}}},
    iterations: [{status: 'approved', artifacts: {checks: {identity, probes: {tracking:'pass'}, flow_passed:{tracking:true}}}}]
  });
  assert.match(overview(undefined), /Phiên tài khoản · Chưa kiểm tra/);
  assert.match(overview('session_still_active'), /Chưa đủ bằng chứng backend/);
  assert.doesNotMatch(overview('pass'), /Chưa đủ bằng chứng backend/);
});

test('creation needs current readback before showing a verified write', t => {
  const panel = missionPanel(t);
  const contracts = {'/api/catalog': {create: {status: 201}}};
  const render = result => panel.renderTabOverviewHtml({
    mission: {summary: {discovery: {response_contracts: contracts}}},
    iterations: [{status: 'approved', artifacts: {checks: {response_contracts: {'/api/catalog': result}}}}]
  });
  assert.match(render(null), /POST . GET .api.catalog · Chưa kiểm tra/);
  assert.match(render('create_not_persisted'), /Chưa tìm thấy bản ghi trong SQLite/);
  assert.match(render('pass'), /Đã tạo và đọc lại qua API và SQLite/);
});

test('older Missions can opt in on reopen or paused build, never during a vote', t => {
  const panel = missionPanel(t);
  panel.state.supportsProjectAI = true;
  const m = {status: 'completed', config: {}};
  panel.state.selectedDetail = {mission: m};
  const offer = () => panel.renderSelectedMissionHtml().includes('id="mc-enable-project-ai" type="checkbox" autocomplete="off" />');
  assert.equal(offer(), true);
  Object.assign(m, {status:'paused', current_phase:'consensus_gate'});
  assert.equal(offer(), false);
  m.current_phase = 'build_loop';
  assert.equal(offer(), true);
  Object.assign(m.config, {project_ai:true, project_ai_calls:6});
  assert.equal(offer(), false);
});

test('legacy parity cannot greenlight a Mission missing backend evidence', t => {
  const html = missionPanel(t).renderTabOverviewHtml({
    mission: { current_overall_parity: 99.29, summary: {backend_flows:['ai_turn','tracking']} }
  });
  assert.match(html, /Luồng backend đã xác minh · 0\/2/);
  assert.match(html, /Chưa đủ bằng chứng backend/);
  assert.doesNotMatch(html, /color:var\(--green\)">99.29%/);
});

test('a generated Docker service is separate from live project proof', t => {
  const panel = missionPanel(t);
  const trial = {path:'/api/<bad>', cases:7, passed:true, attempts:['probe_case_4_status','pass']};
  const summary = {backend_reuse:{collection_trial:trial, reason:'no_verified_fit'},
    discovery:{response_contracts:{'/api/items':{create:{},patch:{},delete:{}}}}};
  const html = panel.renderTabOverviewHtml({mission:{summary}});
  assert.match(html, /7 ca đạt, đã kiểm tra sau khởi động lại/);
  assert.match(html, /Cần kiểm tra tích hợp riêng/);
  assert.match(html, /POST \+ GET \+ PATCH \+ DELETE .*Chưa kiểm tra/);
  assert.doesNotMatch(html, /<bad>/);
});

test('browser requirements need evidence without inflating the feature count', t => {
  const panel = missionPanel(t);
  const summary = {backend_flows:['ai_turn','tracking','browser_tasks','browser_tracking']};
  const checks = {flow_passed:{ai_turn:true,tracking:true},probes:{ai_turn:'pass',tracking:'pass'}};
  const render = () => panel.renderTabOverviewHtml({mission:{summary},
    iterations:[{status:'approved',artifacts:{checks}}]});
  assert.match(render(),/Chưa đủ bằng chứng backend/);
  checks.browser_tasks = checks.browser_tracking = 'pass';
  assert.doesNotMatch(render(),/Chưa đủ bằng chứng backend/);
  assert.match(render(),/đã xác minh · 2\/2/);
  assert.match(render(),/Chat trên điện thoại/);
  assert.match(render(),/Thẻ theo dõi trên trình duyệt/);
});
