import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';

function createStorage() {
  const store = new Map();
  return {
    getItem(k) { return store.has(k) ? store.get(k) : null; },
    setItem(k, v) { store.set(k, String(v)); },
    removeItem(k) { store.delete(k); },
    clear() { store.clear(); },
  };
}

function makeFakeElement(tag, attrs = {}, parent = null) {
  const listeners = new Map();
  const classSet = new Set(String(attrs.class || '').split(/\s+/).filter(Boolean));
  const dataset = {};
  for (const [k, v] of Object.entries(attrs)) {
    if (k.startsWith('data-')) {
      const camel = k.slice(5).replace(/-([a-z])/g, (_m, c) => c.toUpperCase());
      dataset[camel] = v;
    }
  }
  const el = {
    tagName: tag.toUpperCase(),
    id: attrs.id || '',
    attrs,
    dataset,
    parentElement: parent || { querySelector() { return null; } },
    value: attrs.value ?? '',
    checked: Boolean(attrs.checked),
    hidden: Object.prototype.hasOwnProperty.call(attrs, 'hidden'),
    disabled: Object.prototype.hasOwnProperty.call(attrs, 'disabled'),
    style: {},
    scrollHeight: 60,
    scrollTop: 0,
    clientHeight: 400,
    selectionStart: 0,
    selectionEnd: 0,
    isConnected: true,
    focused: false,
    classList: {
      add(c) { classSet.add(c); },
      remove(c) { classSet.delete(c); },
      contains(c) { return classSet.has(c); },
      toggle(c, force) {
        const next = force === undefined ? !classSet.has(c) : Boolean(force);
        if (next) classSet.add(c); else classSet.delete(c);
        return next;
      },
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatchEvent(type, ev = {}) {
      const eventObj = {
        target: el,
        currentTarget: el,
        preventDefault() { eventObj.defaultPrevented = true; },
        stopPropagation() { eventObj.stopped = true; },
        ...ev,
      };
      for (const fn of (listeners.get(type) || [])) fn(eventObj);
      return eventObj;
    },
    click() { return el.dispatchEvent('click'); },
    focus() { el.focused = true; },
    setSelectionRange(a, b) { el.selectionStart = a; el.selectionEnd = b; },
    closest() { return null; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
  return el;
}

function parseElements(html) {
  const els = [];
  const tagRe = /<(button|input|select|textarea|div|span|details)\b([^>]*)>/gi;
  let m;
  while ((m = tagRe.exec(html)) !== null) {
    const tag = m[1];
    const attrStr = m[2] || '';
    const attrs = {};
    const attrRe = /([a-zA-Z0-9_-]+)(?:="([^"]*)")?/g;
    let am;
    while ((am = attrRe.exec(attrStr)) !== null) {
      attrs[am[1]] = am[2] !== undefined ? am[2] : '';
    }
    const el = makeFakeElement(tag, attrs);
    if (tag.toLowerCase() === 'textarea') {
      const closeIdx = html.indexOf('</textarea>', m.index + m[0].length);
      if (closeIdx >= 0) el.value = html.slice(m.index + m[0].length, closeIdx);
    }
    els.push(el);
  }
  return els;
}

function matchesSelector(el, sel) {
  if (sel.startsWith('#')) return el.id === sel.slice(1);
  if (sel.startsWith('.')) return el.classList.contains(sel.slice(1));
  const attrMatch = sel.match(/^\[([a-zA-Z0-9_-]+)(?:="([^"]*)")?\]$/);
  if (attrMatch) {
    const k = attrMatch[1];
    if (!Object.prototype.hasOwnProperty.call(el.attrs, k)) return false;
    return attrMatch[2] === undefined ? true : el.attrs[k] === attrMatch[2];
  }
  return false;
}

function makeFakeContainer() {
  let _html = '';
  let _els = [];
  const container = {
    isConnected: true,
    _agMountGen: 0,
    _agCleanup: null,
    _agApi: null,
    closest() { return null; },
    get innerHTML() { return _html; },
    set innerHTML(val) {
      _html = String(val || '');
      _els = parseElements(_html);
      for (const el of _els) {
        if (el.id === 'ag-sb-groups') {
          el.querySelector = (s) => container.querySelector(s);
          el.querySelectorAll = (s) => container.querySelectorAll(s);
        }
      }
    },
    querySelector(sel) {
      if (sel.includes(' ')) {
        const last = sel.split(/\s+/).pop();
        return _els.find((el) => matchesSelector(el, last)) || null;
      }
      return _els.find((el) => matchesSelector(el, sel)) || null;
    },
    querySelectorAll(sel) {
      if (sel.includes(' ')) {
        const last = sel.split(/\s+/).pop();
        return _els.filter((el) => matchesSelector(el, last));
      }
      return _els.filter((el) => matchesSelector(el, sel));
    },
  };
  return container;
}

function mountAgentChat({
  conversations,
  detailsById = {},
  seenStorageInit = null,
  activeJobsByConv = {},
  sendMessage = null,
  projects = null,
  dashboardSummary = null,
} = {}) {
  const source = readFileSync(new URL('../dashboard/static/agent-chat.js', import.meta.url), 'utf8');
  const localStorage = createStorage();
  if (seenStorageInit) {
    localStorage.setItem('sf_agent_chat_seen_v1', JSON.stringify(seenStorageInit));
  }
  const posted = [];
  let convSeq = 100;
  let currentConvs = conversations.map((c) => ({ ...c }));

  const apiJson = async (url, opts = {}) => {
    const method = (opts.method || 'GET').toUpperCase();
    const body = opts.body ? JSON.parse(opts.body) : null;
    if (method === 'POST') posted.push({ url, body });

    if (url === '/api/projects') {
      return { status: 200, data: projects || [{ name: 'factory', status: 'active', git_branch: 'main' }] };
    }
    if (url.startsWith('/api/dashboard/summary')) {
      return { status: 200, data: dashboardSummary || { ok: false } };
    }
    if (url === '/api/adapters/capabilities') {
      return {
        status: 200,
        data: {
          ok: true,
          adapters: [
            { adapter_id: 'codex_local', production_enabled: 1, supports_readonly: 1, supports_structured_out: 1, supports_usage_metrics: 1, supports_native_resume: 1 },
            { adapter_id: 'agy_local', production_enabled: 1, supports_readonly: 1, supports_structured_out: 1, supports_usage_metrics: 1, supports_native_resume: 1 },
          ],
        },
      };
    }
    if (url.startsWith('/api/ai-cli')) {
      return {
        status: 200,
        data: {
          ok: true,
          adapters: [
            { id: 'codex_local', label: 'OpenAI Codex', available_models: ['gpt-6.3-astra'], config: { default_model: 'gpt-6.3-astra' } },
            { id: 'agy_local', label: 'Antigravity CLI', available_models: ['gemini-4-neon-high'], config: { default_model: 'gemini-4-neon-high' } },
          ],
        },
      };
    }
    if (url.startsWith('/api/conversations?')) {
      return {
        status: 200,
        data: { ok: true, conversations: currentConvs, active_jobs_by_conv: activeJobsByConv, host: 'mac-mini' },
      };
    }
    if (url.startsWith('/api/projects/') && url.endsWith('/conversations') && method === 'POST') {
      const id = `conv_${++convSeq}`;
      const created = {
        id,
        project_id: 'proj_factory',
        project_slug: 'factory',
        title: body.title || 'New',
        session_mode: body.session_mode || 'standard',
        status: 'active',
        updated_at: '2026-12-18T11:00:00Z',
        last_completed_at: null,
      };
      currentConvs.unshift(created);
      detailsById[id] = { ok: true, conversation: created, messages: [], adapter_sessions: [], work_items: [], runs: [] };
      return { status: 201, data: { ok: true, conversation: created } };
    }
    const msgMatch = url.match(/^\/api\/conversations\/([^/]+)\/messages$/);
    if (msgMatch && method === 'POST') {
      if (sendMessage) return sendMessage(body);
      return { status: 200, data: { ok: true } };
    }
    const detMatch = url.match(/^\/api\/conversations\/([^/]+)$/);
    if (detMatch && method === 'GET') {
      const det = detailsById[detMatch[1]];
      return det ? { status: 200, data: det } : { status: 404, data: { ok: false } };
    }
    return { status: 200, data: { ok: true } };
  };

  const script = source
    .replace(/^import\s+\{[\s\S]*?\}\s+from\s+'\.\/chat-visuals\.js\?v=\d+';$/m, '')
    .replace(/^import\s+\{[^}]*\}\s+from\s+'\.\/api-json\.js\?v=\d+';$/m, '')
    .replace(/^export\s+async\s+function\s+renderAntigravityChat/m, 'async function renderAntigravityChat')
    .replace(/^export\s+function\s+renderMarkdown/m, 'function renderMarkdown');

  const docListeners = new Map();
  const win = {
    innerWidth: 1440,
    location: { pathname: '/agent-chat' },
    history: { replaceState() {} },
    addEventListener() {},
    removeEventListener() {},
    toast() {},
  };
  const doc = {
    hidden: false,
    visibilityState: 'visible',
    addEventListener(k, fn) { docListeners.set(k, fn); },
    removeEventListener(k) { docListeners.delete(k); },
    getElementById() { return null; },
  };

  const sandbox = {
    window: win,
    document: doc,
    localStorage,
    TextEncoder,
    URL,
    Date,
    setTimeout,
    clearTimeout,
    setInterval: () => 1,
    clearInterval: () => {},
    console,
    apiJson,
    bindChatVisualEvents: () => {},
    hasWideVisualHtml: () => false,
    isVisualFenceLang: () => false,
    renderStreamingVisualPlaceholder: () => '',
    renderVisualFence: () => '',
  };

  const exported = runInNewContext(script + '\n({ renderAntigravityChat })', sandbox);
  const container = makeFakeContainer();
  return {
    renderAntigravityChat: exported.renderAntigravityChat,
    container,
    posted,
    localStorage,
    cleanup() { container._agCleanup?.(); },
  };
}

test('sidebar uses Archive Box icon, hides PLAN tags, and shows AGY green checkmark until viewed', async () => {
  const convOld = {
    id: 'conv_old',
    project_slug: 'factory',
    title: 'Old Planning Chat',
    session_mode: 'planning',
    updated_at: '2026-12-18T09:00:00Z',
    last_completed_at: '2026-12-18T09:00:00Z',
  };
  const convUnread = {
    id: 'conv_done',
    project_slug: 'factory',
    title: 'Background Finished Chat',
    session_mode: 'standard',
    updated_at: '2026-12-18T10:30:00Z',
    last_completed_at: '2026-12-18T10:30:00Z',
  };
  const ctx = mountAgentChat({
    conversations: [convUnread, convOld],
    detailsById: {
      conv_old: {
        ok: true,
        conversation: convOld,
        messages: [{ id: 1, sender: 'human', content: 'Plan this', created_at: '2026-12-18T08:55:00Z', metadata: { mode: 'planning' } }],
        adapter_sessions: [],
        work_items: [],
        runs: [],
      },
      conv_done: {
        ok: true,
        conversation: convUnread,
        messages: [{ id: 2, sender: 'agent', content: 'All done!', created_at: '2026-12-18T10:30:00Z', metadata: { execution_mode: 'auto' } }],
        adapter_sessions: [],
        work_items: [],
        runs: [],
      },
    },
    seenStorageInit: {
      baselineAt: '2026-12-18T10:00:00Z',
      seenByConv: { conv_old: '2026-12-18T09:00:00Z' },
    },
  });

  try {
    await ctx.renderAntigravityChat(ctx.container);
    const html = ctx.container.innerHTML;

    // 1) Archive icon is box, NOT trash can, and NOT red danger
    assert.ok(html.includes('rect x="2" y="4" width="20" height="5"'), 'Archive box SVG must be rendered');
    assert.ok(!html.includes('M3 6h18'), 'Trash can SVG must not be present');
    assert.ok(!html.includes('ag-mini-act danger'), 'Archive button must not have danger class');

    // 2) No PLAN tag at start of chat in sidebar or empty hero
    assert.ok(!html.includes('ag-thread-mode-tag'), 'No PLAN badge in sidebar');
    assert.ok(html.includes('What should we build today?'), 'Unified greeting shown');

    // 3) AGY unread green checkmark appears ONLY on conv_done (finished after baseline), NOT conv_old
    const checkCount = (html.match(/ag-thread-unread-check/g) || []).length;
    assert.equal(checkCount, 1, 'Exactly one unread completed green checkmark expected');

    // 4) Clicking conv_done marks it seen and clears the green checkmark
    const convDoneBtn = ctx.container.querySelector('[data-conv-id="conv_done"]');
    assert.ok(convDoneBtn, 'conv_done sidebar button should exist');
    await convDoneBtn.click();
    await new Promise((r) => setTimeout(r, 15));
    assert.ok(!ctx.container.innerHTML.includes('ag-thread-unread-check'), 'Green checkmark clears after user clicks chat');

    // 5) Opening legacy session_mode='planning' conv_old does NOT display topbar Plan pill or force Plan mode
    const convOldBtn = ctx.container.querySelector('[data-conv-id="conv_old"]');
    await convOldBtn.click();
    await new Promise((r) => setTimeout(r, 15));
    assert.ok(!ctx.container.innerHTML.includes('ag-meta-pill plan'), 'No Plan badge in chat topbar');
    const planToggle = ctx.container.querySelector('#ag-toggle-plan-mode');
    assert.equal(planToggle.attrs['aria-pressed'], 'false', 'Opening thread must not lock Plan mode ON');
  } finally {
    ctx.cleanup();
  }
});

test('Codex Plan (multi & 1-model) and Goal modes toggle cleanly inside normal chat and send expected payloads', async () => {
  const ctx = mountAgentChat({ conversations: [] });
  try {
    await ctx.renderAntigravityChat(ctx.container);

    // 1) Toggle Plan mode ON -> open Plan panel -> switch to 1 model -> send prompt
    ctx.container.querySelector('#ag-toggle-plan-mode').click();
    assert.equal(ctx.container.querySelector('#ag-toggle-plan-mode').attrs['aria-pressed'], 'true');
    assert.ok(ctx.container.innerHTML.includes('Multi (2)'), 'Multi-model Plan is default');

    ctx.container.querySelector('#ag-toggle-plan-panel').click();
    assert.ok(ctx.container.innerHTML.includes('data-plan-engine="single"'), 'Plan panel exposes 1-model option');
    ctx.container.querySelector('[data-plan-engine="single"]').click();
    assert.ok(ctx.container.innerHTML.includes('1m ▾'), 'Switched to 1-model Plan mode');

    await ctx.container._agApi.sendPrompt('Design clean goal mode');
    const createCall = ctx.posted.find((p) => p.url.endsWith('/conversations'));
    const planMsgCall = ctx.posted.find((p) => p.url.endsWith('/messages'));
    assert.equal(createCall.body.session_mode, 'standard', 'New conversation must ALWAYS be unified standard chat');
    assert.equal(planMsgCall.body.mode, 'plan_single', '1-model Plan dispatches mode=plan_single');

    // 2) Toggle Goal mode ON in the SAME thread -> configure criteria -> send prompt
    ctx.container.querySelector('#ag-toggle-goal-mode').click();
    assert.equal(ctx.container.querySelector('#ag-toggle-goal-mode').attrs['aria-pressed'], 'true');
    assert.ok(ctx.container.querySelector('#ag-goal-criteria'), 'Goal criteria input rendered');
    ctx.container.querySelector('#ag-goal-criteria').dispatchEvent('input', { target: { value: 'All tests pass 100%' } });
    ctx.container.querySelector('#ag-goal-max-iters').dispatchEvent('change', { target: { value: '8' } });

    await ctx.container._agApi.sendPrompt('Implement and verify goal loop');
    const goalCall = ctx.posted.filter((p) => p.url.endsWith('/messages')).pop();
    assert.equal(goalCall.body.mode, 'goal');
    assert.equal(goalCall.body.goal_config.max_iterations, 8);
    assert.equal(goalCall.body.goal_config.success_criteria, 'All tests pass 100%');

    // After Goal turn finishes, thread cleanly returns to normal chat (never locked)
    assert.equal(ctx.container.querySelector('#ag-toggle-goal-mode').attrs['aria-pressed'], 'false');
    assert.equal(ctx.container.querySelector('#ag-toggle-plan-mode').attrs['aria-pressed'], 'false');

    // 3) Shift+Tab cycles Normal -> Plan -> Goal -> Normal cleanly
    ctx.container.querySelector('#ag-textarea').dispatchEvent('keydown', { key: 'Tab', shiftKey: true, isComposing: false });
    assert.equal(ctx.container.querySelector('#ag-toggle-plan-mode').attrs['aria-pressed'], 'true');
    assert.equal(ctx.container.querySelector('#ag-toggle-goal-mode').attrs['aria-pressed'], 'false');

    ctx.container.querySelector('#ag-textarea').dispatchEvent('keydown', { key: 'Tab', shiftKey: true, isComposing: false });
    assert.equal(ctx.container.querySelector('#ag-toggle-plan-mode').attrs['aria-pressed'], 'false');
    assert.equal(ctx.container.querySelector('#ag-toggle-goal-mode').attrs['aria-pressed'], 'true');

    ctx.container.querySelector('#ag-textarea').dispatchEvent('keydown', { key: 'Tab', shiftKey: true, isComposing: false });
    assert.equal(ctx.container.querySelector('#ag-toggle-plan-mode').attrs['aria-pressed'], 'false');
    assert.equal(ctx.container.querySelector('#ag-toggle-goal-mode').attrs['aria-pressed'], 'false');
  } finally {
    ctx.cleanup();
  }
});

test('Final Plan card exposes Run with Goal button and hands off the stored plan ID in the same thread', async () => {
  const conv = {
    id: 'conv_plan_handoff',
    project_slug: 'factory',
    title: 'Feature Plan',
    session_mode: 'standard',
    updated_at: '2026-12-18T10:40:00Z',
    last_completed_at: '2026-12-18T10:40:00Z',
  };
  const ctx = mountAgentChat({
    conversations: [conv],
    detailsById: {
      conv_plan_handoff: {
        ok: true,
        conversation: conv,
        messages: [
          { id: 10, sender: 'human', content: 'Plan feature X', created_at: '2026-12-18T10:39:00Z', metadata: { mode: 'plan_single' } },
          {
            id: 11,
            sender: 'agent',
            adapter_id: 'codex_local',
            model: 'gpt-6.3-astra',
            content: '1. Edit file A\n2. Add test B',
            created_at: '2026-12-18T10:40:00Z',
            metadata: { mode: 'plan_single', plan_engine: 'single', is_final_plan: true, planning_turn_id: 'splan_1' },
          },
        ],
        adapter_sessions: [],
        work_items: [],
        runs: [],
      },
    },
  });
  try {
    await ctx.renderAntigravityChat(ctx.container, { initialConvId: 'conv_plan_handoff' });
    const runGoalBtn = ctx.container.querySelector('[data-plan-run-goal="1"]');
    assert.ok(runGoalBtn, 'Final Plan card must expose Run with Goal CTA');
    await runGoalBtn.click();
    await new Promise((r) => setTimeout(r, 15));
    const goalCall = ctx.posted.find((p) => p.url === '/api/conversations/conv_plan_handoff/messages');
    assert.ok(goalCall, 'Clicking Run with Goal must post directly to the same conversation');
    assert.equal(goalCall.body.mode, 'goal');
    assert.equal(goalCall.body.goal_config.from_plan_id, '11');
    assert.equal(goalCall.body.goal_config.plan_context, undefined);
  } finally {
    ctx.cleanup();
  }
});

const lastMessage = ctx => ctx.posted.filter(p => p.url.endsWith('/messages')).at(-1)?.body;

function threadWithMessages(messages, options = {}) {
  const conversation = { id: 'thread', title: 'Project', project_slug: 'factory', session_mode: 'standard', ...options };
  return mountAgentChat({
    conversations: [conversation],
    detailsById: { thread: { ok: true, conversation, messages, adapter_sessions: [], work_items: [], runs: [] } },
  });
}

test('Review survives Goal toggling and explicitly exits Goal on /review', async t => {
  const ctx = mountAgentChat({ conversations: [] });
  t.after(() => ctx.cleanup());
  await ctx.renderAntigravityChat(ctx.container);
  const api = ctx.container._agApi;
  await api.sendPrompt('/review');
  ctx.container.querySelector('#ag-toggle-goal-mode').click();
  assert.ok(ctx.container.innerHTML.includes('value="auto" selected'));
  ctx.container.querySelector('#ag-toggle-goal-mode').click();
  assert.ok(ctx.container.innerHTML.includes('value="review" selected'));
  await api.sendPrompt('/goal');
  await api.sendPrompt('/review Inspect without applying');
  assert.equal(lastMessage(ctx).mode, 'review');
  assert.equal(lastMessage(ctx).goal_config, undefined);
  await api.sendPrompt('/turbo');
  api.newChat();
  assert.ok(ctx.container.innerHTML.includes('value="auto" selected'));
  assert.equal(JSON.parse(ctx.localStorage.getItem('sf_agent_chat_prefs_v1')).selectedMode, 'auto');
});

test('Plan requires fresh Auto opt-in each turn even if restored config specified Turbo', async t => {
  const ctx = threadWithMessages([{ id: 1, sender: 'human', content: 'Plan', metadata: { mode: 'planning' } }], {
    planning_config: {
      team_mode: 'auto', auto_execute: true, executor_permission_mode: 'turbo',
      participants: [{ adapter_id: 'codex_local' }, { adapter_id: 'agy_local' }],
    },
  });
  t.after(() => ctx.cleanup());
  await ctx.renderAntigravityChat(ctx.container, { initialConvId: 'thread' });
  const api = ctx.container._agApi;
  await api.sendPrompt('/plan First');
  assert.equal(lastMessage(ctx).planning_config.auto_execute, false);
  await api.sendPrompt('/autoexec');
  assert.ok(ctx.container.innerHTML.includes('value="auto" selected'));
  await api.sendPrompt('Second');
  assert.equal(lastMessage(ctx).planning_config.auto_execute, true);
  assert.equal(lastMessage(ctx).planning_config.executor_permission_mode, 'auto');
  await api.sendPrompt('/plan Third');
  assert.equal(lastMessage(ctx).planning_config.auto_execute, false);
});

test('Plan errors, clarification and nonfinal synthesis never offer execution. Goal labels distinguish simulations', async t => {
  const metadata = [
    { mode: 'planning', phase: 'synthesis', is_final_plan: false },
    { mode: 'planning', phase: 'synthesis', is_final_plan: true, status: 'error' },
    { mode: 'planning', phase: 'synthesis', is_final_plan: true, needs_user_input: true },
    { mode: 'plan_single', is_final_plan: true, needs_user_input: true },
    { mode: 'plan_single', is_final_plan: true, dry_run: true },
    { mode: 'plan_single', is_final_plan: true, error_kind: 'permission_denied' },
    { mode: 'goal', phase: 'goal_final', goal_outcome: 'dry_run' },
    { mode: 'goal', phase: 'goal_final', goal_outcome: 'achieved' },
  ];
  const ctx = threadWithMessages(metadata.map((md, i) => ({ id: i + 1, sender: 'agent', content: 'Result', metadata: md })));
  t.after(() => ctx.cleanup());
  await ctx.renderAntigravityChat(ctx.container, { initialConvId: 'thread' });
  assert.doesNotMatch(ctx.container.innerHTML, /data-plan-(?:execute|run-goal)|data-goal-continue/);
  assert.ok(ctx.container.innerHTML.includes('Mô phỏng Goal'));
  assert.ok(ctx.container.innerHTML.includes('Mô hình báo đã đạt Goal'));
});

test('Permission retry treats old slash commands as literal content', async t => {
  const ctx = threadWithMessages([
    { id: 1, sender: 'human', content: '/turbo write', metadata: {} },
    { id: 2, sender: 'agent', content: 'Denied', metadata: { execution_mode: 'review', error_kind: 'permission_denied' } },
  ]);
  t.after(() => ctx.cleanup());
  await ctx.renderAntigravityChat(ctx.container, { initialConvId: 'thread' });
  ctx.container.querySelector('[data-perm-retry-mode="auto"]').click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(lastMessage(ctx).mode, 'auto');
  assert.equal(lastMessage(ctx).content, '/turbo write');
});

test('Turbo retry preserves the Review draft and does not elevate a queued message', async t => {
  const conversation = { id: 'thread', title: 'Review', project_slug: 'factory', session_mode: 'standard' };
  const ctx = mountAgentChat({
    conversations: [conversation],
    detailsById: { thread: { ok: true, conversation, messages: [
      { id: 1, sender: 'human', content: 'Retry only this', metadata: {} },
      { id: 2, sender: 'agent', content: 'Denied', metadata: { execution_mode: 'review', error_kind: 'permission_denied' } },
    ] } },
    sendMessage: body => ({ status: 202, data: {
      ok: true, async: true, queued: Boolean(body.queue_if_busy),
      job: { job_id: 'retry', status: 'running', mode: 'standard', execution_mode: 'turbo' },
    } }),
  });
  t.after(() => ctx.cleanup());
  await ctx.renderAntigravityChat(ctx.container, { initialConvId: 'thread' });
  ctx.container._agApi.insertPrompt('Unrelated draft');
  ctx.container.querySelector('[data-perm-retry-mode="turbo"]').click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(lastMessage(ctx).mode, 'turbo');
  assert.equal(lastMessage(ctx).content, 'Retry only this');
  assert.ok(ctx.container.innerHTML.includes('Unrelated draft'));
  await ctx.container._agApi.sendPrompt('Read only');
  assert.equal(lastMessage(ctx).queue_if_busy, true);
  assert.equal(lastMessage(ctx).mode, 'review');
});

test('Reopening a running Turbo conversation does not elevate the next turn', async t => {
  const conversation = { id: 'thread', title: 'Ongoing', project_slug: 'factory', session_mode: 'standard' };
  const ctx = mountAgentChat({
    conversations: [conversation],
    detailsById: { thread: { ok: true, conversation, messages: [],
      active_job: { job_id: 'active', status: 'running', mode: 'standard', execution_mode: 'turbo' },
    } },
  });
  t.after(() => ctx.cleanup());
  await ctx.renderAntigravityChat(ctx.container, { initialConvId: 'thread' });
  await ctx.container._agApi.sendPrompt('Next request');
  assert.equal(lastMessage(ctx).queue_if_busy, true);
  assert.equal(lastMessage(ctx).mode, 'auto');
});

test('A late async response cannot select its old conversation after New Chat', async t => {
  let complete;
  const pending = new Promise(resolve => { complete = resolve; });
  const ctx = mountAgentChat({ conversations: [], sendMessage: () => pending });
  t.after(() => ctx.cleanup());
  await ctx.renderAntigravityChat(ctx.container);
  const api = ctx.container._agApi;
  const sent = api.sendPrompt('Old request');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(lastMessage(ctx).content, 'Old request');
  api.newChat();
  complete({ status: 200, data: { ok: true, async: true, job: { job_id: 'old', status: 'running' } } });
  await sent;
  assert.equal(api.getActiveConvId(), null);
  assert.equal(ctx.container.querySelector('#ag-queue-btn'), null);
});

test('Workspace dock advertises the same effective permissions as the composer', async t => {
  const ctx = mountAgentChat({ conversations: [] });
  t.after(() => ctx.cleanup());
  let reported;
  await ctx.renderAntigravityChat(ctx.container, { workspaceDock: true, onAdaptersReady: info => { reported = info.mode; } });
  const api = ctx.container._agApi;
  await api.sendPrompt('/review');
  assert.equal(reported, 'review');
  ctx.container.querySelector('#ag-toggle-goal-mode').click();
  assert.equal(reported, 'auto');
  ctx.container.querySelector('#ag-toggle-plan-mode').click();
  assert.equal(reported, 'review');
  assert.ok(ctx.container.querySelector('#ag-dock-mode').disabled);
  await api.sendPrompt('/autoexec');
  assert.equal(reported, 'auto');
});

test('Switching threads isolates the draft and restores it on return', async t => {
  const conversations = ['first', 'second'].map(id => ({ id, title: id, project_slug: 'factory', session_mode: 'standard' }));
  const detailsById = Object.fromEntries(conversations.map(conversation => [conversation.id, {
    ok: true, conversation, messages: [], adapter_sessions: [], work_items: [], runs: [],
  }]));
  const ctx = mountAgentChat({ conversations, detailsById });
  t.after(() => ctx.cleanup());
  await ctx.renderAntigravityChat(ctx.container, { initialConvId: 'first' });
  ctx.container._agApi.insertPrompt('Draft for first only');
  ctx.container.querySelector('[data-conv-id="second"]').click();
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(!ctx.container.innerHTML.includes('Draft for first only'));
  ctx.container.querySelector('[data-conv-id="first"]').click();
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(ctx.container.innerHTML.includes('Draft for first only'));
});

test('Three pinned factories render in exact pin_order (1 -> 2 -> 3) across sidebar, composer, and dashboard home', async t => {
  const pinnedProjects = [
    { name: 'onlydict', display_name: 'onlydict', status: 'active', pinned: false, pin_order: 999, health_score: 94, git_branch: 'main' },
    { name: 'agent-browser-factory', display_name: 'Agent Browser Factory', status: 'active', pinned: true, pin_order: 3, health_score: 72, git_branch: '' },
    { name: 'content-factory', display_name: 'Content Factory', status: 'active', pinned: true, pin_order: 2, health_score: 78, git_branch: 'main' },
  ];
  const ctx = mountAgentChat({
    conversations: [
      { id: 'c_od', title: 'OnlyDict task', project_slug: 'onlydict', session_mode: 'standard', updated_at: '2026-12-18T12:00:00Z' },
    ],
    projects: pinnedProjects,
    dashboardSummary: {
      ok: true,
      factory: { name: 'factory', display_name: 'SoftwareFactory', status: 'active', pinned: true, pin_order: 1, is_factory: true, git_branch: 'main', git_dirty: 0 },
      projects_summary: {
        total: 3,
        active: 3,
        paused: 0,
        archived: 0,
        healthy: 1,
        warning: 2,
        critical: 0,
        avg_health_score: 81,
        active_projects: pinnedProjects,
      },
      storage: { volumes: {}, guard: { passed: 46, total: 46, leaks_count: 0 } },
      control_plane: { ok: true, open_findings_count: 0, open_findings: [], live_runs: [], recent_runs: [] },
    },
  });
  t.after(() => ctx.cleanup());
  await ctx.renderAntigravityChat(ctx.container, { showDashboardOverview: true });

  const html = ctx.container.innerHTML;
  // 1) Sidebar pinned groups appear in exact order: factory -> content-factory -> agent-browser-factory -> onlydict
  const sbMatches = [...html.matchAll(/data-proj-select="([^"]+)"/g)].map(m => m[1]);
  assert.deepEqual(sbMatches, ['factory', 'content-factory', 'agent-browser-factory', 'onlydict']);

  // 2) Composer <optgroup label="Pinned"> lists all 3 display names in order
  const pinnedOptgroup = html.match(/<optgroup label="Pinned">([\s\S]*?)<\/optgroup>/);
  assert.ok(pinnedOptgroup, 'Pinned optgroup must exist');
  assert.ok(pinnedOptgroup[1].includes('>SoftwareFactory</option>'));
  assert.ok(pinnedOptgroup[1].includes('>Content Factory</option>'));
  assert.ok(pinnedOptgroup[1].includes('>Agent Browser Factory</option>'));
  assert.ok(
    pinnedOptgroup[1].indexOf('SoftwareFactory') < pinnedOptgroup[1].indexOf('Content Factory')
    && pinnedOptgroup[1].indexOf('Content Factory') < pinnedOptgroup[1].indexOf('Agent Browser Factory'),
  );

  // 3) Dashboard Home board lists all 3 pinned rows first with friendly display names
  const dashRows = [...html.matchAll(/data-dash-select-proj="([^"]+)"/g)].map(m => m[1]);
  assert.deepEqual(dashRows, ['factory', 'content-factory', 'agent-browser-factory', 'onlydict']);
  assert.ok(html.includes('is-pinned-last'), 'Last pinned sidebar group has clean divider class');
});

test('Permission denied shows the actual requested mode, reason, and stops retry loops', async t => {
  const ctx = threadWithMessages([
    { id: 1, sender: 'human', content: 'Run command', metadata: {} },
    { id: 2, sender: 'agent', adapter_id: 'codex_local', content: 'Blocked', metadata: { execution_mode: 'auto', error_kind: 'permission_denied', permission_reason: 'Docker is disabled', permission_retry_count: 1 } },
  ]);
  t.after(() => ctx.cleanup());
  await ctx.renderAntigravityChat(ctx.container, { initialConvId: 'thread' });
  assert.match(ctx.container.innerHTML, /Thiếu quyền · auto/);
  assert.match(ctx.container.innerHTML, /Quyền bị chặn: Docker is disabled/);
  assert.equal(ctx.container.querySelector('[data-perm-retry-idx="1"]'), null);
});
