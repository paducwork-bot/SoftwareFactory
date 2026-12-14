import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';
import { apiJson } from '../dashboard/static/api-json.js';

function client(fetch) {
  const window = { fetch, location: { origin: 'http://localhost' } };
  const script = readFileSync(new URL('../dashboard/static/sf-api.js', import.meta.url), 'utf8');
  runInNewContext(script, { window, Headers, Response, URL });
  return window;
}

test('only concurrent reads of the same generation share a response', async () => {
  const reads = [];
  const api = client((url, init) => {
    if (init?.method === 'POST') return Promise.resolve(new Response('ok'));
    return new Promise(resolve => reads.push(resolve));
  });
  const old = api.fetch('/api/projects');
  await api.fetch('/api/workspace/save', { method: 'POST' });
  const current = api.fetch('/api/projects');
  assert.equal(reads.length, 2);
  reads[0](new Response('old'));
  assert.equal(await (await old).text(), 'old');
  const concurrent = api.fetch('/api/projects');
  assert.equal(reads.length, 2);
  reads[1](new Response('new'));
  for (const response of await Promise.all([current, concurrent, api.fetch('/api/projects')])) {
    assert.equal(await response.text(), 'new');
  }
  assert.equal(await (await api.fetch('/api/projects')).text(), 'new');
  assert.equal(reads.length, 2);
});

test('large response bodies are bounded and clearing ignores outstanding reads', async () => {
  const api = client(async () => new Response(new Uint8Array(1_000_000)));
  for (let i = 0; i < 20; i++) {
    await (await api.fetch('/api/projects/' + i)).arrayBuffer();
  }
  assert.equal(api.sfApiCache.size(), 16);
  const pending = api.fetch('/api/projects/pending');
  api.sfApiCache.clear();
  await pending;
  assert.equal(api.sfApiCache.size(), 0);
});

test('the first reader consumes the original response and peers get independent bodies', async () => {
  for (const url of ['/api/projects', '/api/kpi/summary']) {
    const original = new Response('payload');
    const api = client(async () => original);
    const first = api.fetch(url).then(response => {
      assert.equal(response, original);
      return response.text();
    });
    const peers = Array.from({ length: 3 }, () => api.fetch(url).then(response => response.text()));
    assert.deepEqual(await Promise.all([first, ...peers]), Array(4).fill('payload'));
  }
});

test('known oversized responses are passed through without cloning or caching', async () => {
  let clones = 0;
  const original = new Response(new Uint8Array(1_500_001), { headers: { 'Content-Length': '1500001' } });
  original.clone = () => { clones++; throw new Error('unexpected clone'); };
  const api = client(async () => original);
  assert.equal(await api.fetch('/api/projects'), original);
  assert.equal(api.sfApiCache.size(), 0);
  assert.equal(clones, 0);
});

test('a failed shared request releases its slot for the next attempt', async () => {
  let attempts = 0;
  const api = client(async () => {
    if (++attempts === 1) throw new Error('offline');
    return new Response('recovered');
  });
  const read = () => api.fetch('/api/projects');
  await Promise.all([assert.rejects(read(), /offline/), assert.rejects(read(), /offline/)]);
  assert.equal(await (await read()).text(), 'recovered');
  assert.equal(attempts, 2);
});

test('JSON requests preserve options and report non-JSON errors', async t => {
  const { signal } = new AbortController();
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    assert.equal(init.signal, signal);
    assert.equal(init.credentials, 'same-origin');
    assert.equal(init.headers['X-SF-Requested-With'], 'SoftwareFactory');
    assert.equal(init.headers['Content-Type'], 'application/json');
    assert.equal(init.method, 'POST');
    assert.equal(init.body, '{}');
    return url === '/ok' ? Response.json({ answer: 42 }) : new Response('bad gateway', { status: 502 });
  });
  const opts = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}', signal };
  assert.deepEqual(await apiJson('/ok', opts), { status: 200, data: { answer: 42 } });
  assert.deepEqual(await apiJson('/error', opts), { status: 502, data: { ok: false, error: 'HTTP 502' } });
});

test('unauthorized JSON requests redirect before parsing, aborted reads still reject', async t => {
  globalThis.window = { location: { href: '/' } };
  t.after(() => { delete globalThis.window; });
  t.mock.method(globalThis, 'fetch', async (_, init) => {
    init.signal?.throwIfAborted();
    return { status: 401 };
  });
  await assert.rejects(apiJson('/private'), /Unauthorized/);
  assert.equal(window.location.href, '/login');
  await assert.rejects(apiJson('/read', { signal: AbortSignal.abort() }), { name: 'AbortError' });
});
