// SoftwareFactory Control Plane — Phase 3 Persistent Project Chat, Mini-Chat & KPIs ES Module (v4.0.1)

const CSRF_HEADER = { 'X-SF-Requested-With': 'SoftwareFactory' };

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

async function apiJson(url, opts = {}) {
  const headers = { ...CSRF_HEADER, ...(opts.headers || {}) };
  const res = await fetch(url, { ...opts, headers, credentials: 'same-origin' });
  if (res.status === 401) {
    window.location.href = '/login';
    throw new Error('Unauthorized');
  }
  const data = await res.json().catch(() => ({ ok: false, error: `HTTP ${res.status}` }));
  return { status: res.status, data };
}

export async function mountFeatureMiniChat(container, projectSlug, featureId, adapters = []) {
  if (!container || !projectSlug) return;
  const gen = (container._cpMiniChatGen || 0) + 1;
  container._cpMiniChatGen = gen;
  const isStale = () => container._cpMiniChatGen !== gen || !container.isConnected;
  const verified = adapters.filter((a) => Number(a.production_enabled) === 1);
  const adapterOpts = ['<option value="">Auto (Policy Default)</option>']
    .concat(verified.map((a) => `<option value="${esc(a.adapter_id)}">${esc(a.adapter_id)}</option>`))
    .join('');

  container.innerHTML = `
    <div style="border-top:1px solid var(--border);padding-top:8px;margin-top:8px">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;margin-bottom:6px">
        <span style="font-size:11px;font-weight:600;color:var(--muted);text-transform:uppercase">
          💬 Persistent ${featureId ? 'Feature Mini-Chat' : 'Project Agent Chat'}
        </span>
        <select id="cp-chat-adapter" class="input-dark" style="height:24px;font-size:10.5px;padding:0 6px">${adapterOpts}</select>
      </div>
      <div id="cp-chat-messages" style="max-height:170px;overflow:auto;background:var(--bg);border:1px solid var(--border);border-radius:6px;padding:6px;margin-bottom:6px;font-size:11px">
        <div style="color:var(--muted)">Loading conversation...</div>
      </div>
      <div style="display:flex;gap:5px;align-items:stretch">
        <input id="cp-chat-input" class="input-dark" placeholder="Hỏi đáp hoặc giao việc (vd: fix bug / review feature)..." style="flex:1;height:28px;font-size:11px;padding:0 8px">
        <button id="cp-chat-send" class="btn btn-xs btn-primary" style="height:28px">Send</button>
      </div>
    </div>
  `;

  let activeConvId = null;
  const msgBox = container.querySelector('#cp-chat-messages');
  const inputEl = container.querySelector('#cp-chat-input');
  const sendBtn = container.querySelector('#cp-chat-send');
  const adapterSel = container.querySelector('#cp-chat-adapter');

  async function ensureConversation() {
    const q = featureId ? `?feature=${encodeURIComponent(featureId)}` : '';
    const { data } = await apiJson(`/api/projects/${encodeURIComponent(projectSlug)}/conversations${q}`);
    if (isStale()) return;
    if (data && data.ok && data.conversations?.length) {
      activeConvId = data.conversations[0].id;
    } else {
      const created = await apiJson(`/api/projects/${encodeURIComponent(projectSlug)}/conversations`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ feature_id: featureId || null }),
      });
      if (isStale()) return;
      if (created.data?.ok) activeConvId = created.data.conversation.id;
    }
    if (activeConvId && !isStale()) await renderMessages();
  }

  async function renderMessages() {
    if (!activeConvId || !msgBox || isStale()) return;
    const convAtStart = activeConvId;
    const { data } = await apiJson(`/api/conversations/${encodeURIComponent(convAtStart)}`);
    if (isStale() || activeConvId !== convAtStart) return;
    if (!data || !data.ok) return;
    const msgs = data.messages || [];
    if (!msgs.length) {
      msgBox.innerHTML = '<div style="color:var(--muted)">Bắt đầu hội thoại liên tục (giữ nguyên ngữ cảnh khi đổi CLI).</div>';
      return;
    }
    msgBox.innerHTML = msgs.map((m) => `
      <div style="margin-bottom:5px;padding:4px 6px;border-radius:5px;background:${m.sender === 'human' ? 'rgba(59,130,246,.10)' : 'transparent'}">
        <strong style="color:${m.sender === 'human' ? 'var(--accent)' : m.sender === 'system' ? 'var(--yellow)' : 'var(--green)'}">${esc(m.sender)}</strong>
        ${m.adapter_id ? `<span class="mono" style="font-size:10px;color:var(--muted)"> (${esc(m.adapter_id)})</span>` : ''}
        ${m.linked_work_id ? `<span class="mono" style="font-size:10px;color:var(--accent)"> [${esc(m.linked_work_id)}]</span>` : ''}
        <div style="white-space:pre-wrap;margin-top:2px">${esc(m.content)}</div>
      </div>
    `).join('');
    msgBox.scrollTop = msgBox.scrollHeight;
  }

  async function doSend() {
    const text = (inputEl?.value || '').trim();
    if (!text || !activeConvId || isStale()) return;
    sendBtn.disabled = true;
    try {
      const { data } = await apiJson(`/api/conversations/${encodeURIComponent(activeConvId)}/messages`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          content: text,
          adapter_id: adapterSel?.value || '',
          feature_id: featureId || null,
          mode: 'auto',
        }),
      });
      if (isStale()) return;
      if (data?.ok) {
        inputEl.value = '';
        await renderMessages();
      } else if (typeof window.toast === 'function') {
        window.toast(`❌ ${data?.error || 'Chat failed'}`, 'var(--red)');
      }
    } finally {
      if (!isStale()) sendBtn.disabled = false;
    }
  }

  sendBtn?.addEventListener('click', doSend);
  inputEl?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      doSend();
    }
  });

  await ensureConversation();
}

export async function renderKPISummary(container, projectSlug = '') {
  if (!container) return;
  const gen = (container._cpKpiGen || 0) + 1;
  container._cpKpiGen = gen;
  const q = projectSlug ? `?project=${encodeURIComponent(projectSlug)}` : '';
  const { data } = await apiJson(`/api/kpi/summary${q}`);
  if (container._cpKpiGen !== gen || !container.isConnected) return;
  if (!data || !data.ok) {
    container.innerHTML = `<div style="font-size:11px;color:var(--muted)">${esc(data?.error || 'KPI unavailable')}</div>`;
    return;
  }
  const k = data.north_star_kpis || {};
  const t = data.totals || {};
  container.innerHTML = `
    <div style="display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;font-size:11px">
      <div style="padding:6px 8px;border:1px solid var(--border);border-radius:6px;background:var(--bg);display:flex;flex-direction:column;gap:2px">
        <div style="color:var(--muted);font-size:10px">Cost / Verified Feature</div>
        <strong class="mono" style="color:var(--text)">${k.cost_per_verified_feature_usd != null ? '$' + k.cost_per_verified_feature_usd.toFixed(4) : '—'}</strong>
        <div style="color:var(--muted);font-size:10px;margin-top:auto">${k.tokens_per_verified_feature != null ? k.tokens_per_verified_feature + ' tok' : '0 merged'}</div>
      </div>
      <div style="padding:6px 8px;border:1px solid var(--border);border-radius:6px;background:var(--bg);display:flex;flex-direction:column;gap:2px">
        <div style="color:var(--muted);font-size:10px">Time to Verified Output</div>
        <strong class="mono" style="color:var(--text)">${k.time_to_verified_output_seconds != null ? k.time_to_verified_output_seconds.toFixed(1) + 's' : '—'}</strong>
        <div style="color:var(--muted);font-size:10px;margin-top:auto">exported: ${t.delivery_status_counts?.exported || 0}</div>
      </div>
      <div style="padding:6px 8px;border:1px solid var(--border);border-radius:6px;background:var(--bg);display:flex;flex-direction:column;gap:2px">
        <div style="color:var(--muted);font-size:10px">Human Interv. / Feature</div>
        <strong class="mono" style="color:var(--text)">${k.human_interventions_per_completed_feature != null ? k.human_interventions_per_completed_feature : '—'}</strong>
        <div style="color:var(--muted);font-size:10px;margin-top:auto">verified: ${k.verified_merged_features || 0}</div>
      </div>
    </div>
  `;
}

window.sfProjectChat = {
  mountFeatureMiniChat,
  renderKPISummary,
};
