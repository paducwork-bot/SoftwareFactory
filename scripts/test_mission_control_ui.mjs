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
    '\n({ state, refreshMissionData, stopMissionControlPolling, renderSelectedMissionHtml })',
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
