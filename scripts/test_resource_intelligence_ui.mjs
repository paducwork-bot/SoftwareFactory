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
