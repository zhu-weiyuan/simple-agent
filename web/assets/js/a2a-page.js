// A2A collaboration page controller (ES module).
import { $, h, clearEl } from './lib/dom.js';
import { createApiClient } from './lib/api.js';
import { initSharedChrome, a2aCounts, resultText, statusTagClass } from './lib/page-common.js';

function getAuth() {
  try { return JSON.parse(localStorage.getItem('sa_auth') || 'null'); } catch { return null; }
}
const api = createApiClient({ getAuth });

let allTasks = [];
let highlightedTaskId = null;
let knownAgents = ['local'];

function tag(state, label) {
  return h('span', { class: `tag ${statusTagClass(state)}`, text: label || state || '未知' });
}

function safeDuration(n) {
  const value = Number(n);
  return Number.isFinite(value) ? `${value.toFixed(1)}s` : '-';
}

function showToast(message, isError = false) {
  const box = $('submitMsg');
  clearEl(box);
  if (isError) {
    box.appendChild(h('span', { class: 'err', text: message }));
  } else {
    box.textContent = message;
  }
}

async function loadAgents() {
  try {
    const d = await api.jget('/a2a/agents');
    const sel = $('agentSel');
    const current = sel.value;
    clearEl(sel);
    const list = (d.agents || []).map((a) => a.name).filter(Boolean);
    if (!list.includes('local')) list.unshift('local');
    knownAgents = list.slice(0, 6);
    for (const name of list) {
      sel.appendChild(h('option', { value: name, text: name }));
    }
    if (list.includes(current)) sel.value = current;
  } catch {
    // Fallback option already present in HTML.
  }
}

async function loadCard() {
  const box = $('cardBox');
  clearEl(box);
  try {
    const d = await api.jget('/a2a/.well-known/agent.json');
    const tools = Array.isArray(d.tools) ? d.tools.map((t) => (typeof t === 'string' ? t : t.name)).filter(Boolean) : [];
    box.append(
      h('div', { style: 'display:flex;align-items:center;gap:8px;flex-wrap:wrap' },
        h('strong', { style: 'font-size:15px', text: d.name || 'SimpleAgent' }),
        tag('completed', `v${d.version || '2.1'}`)),
      h('div', { class: 'muted', style: 'margin-top:6px', text: d.description || 'Agent-to-Agent 协作服务' }),
      h('div', { class: 'muted', style: 'margin-top:6px', text: `服务地址：${d.url || '–'} · 传输协议：${d.preferredTransport || 'http'}` }),
    );
    if (tools.length) {
      const wrap = h('div', { style: 'margin-top:10px;display:flex;flex-wrap:wrap;gap:5px' });
      for (const name of tools.slice(0, 18)) wrap.appendChild(h('span', { class: 'tag', text: name }));
      box.appendChild(wrap);
    }
  } catch (e) {
    box.appendChild(h('span', { class: 'err', text: `Agent Card 加载失败：${e.message}` }));
  }
}

function renderTaskRows() {
  const tbody = $('taskRows');
  clearEl(tbody);
  const filter = $('stateFilter').value;
  const rows = filter ? allTasks.filter((t) => t.state === filter) : allTasks;
  if (!rows.length) {
    tbody.appendChild(h('tr', {}, h('td', { colspan: 6, class: 'muted', text: filter ? `没有状态为 ${filter} 的任务` : '暂无 A2A 任务' })));
    return;
  }
  for (const t of rows) {
    const canCancel = ['submitted', 'working', 'cancel_requested'].includes(t.state);
    const tr = h('tr', {},
      h('td', {}, h('code', { text: t.taskId, title: t.taskId, style: 'word-break:break-all' })),
      h('td', {}, tag(t.state)),
      h('td', { class: 'muted', text: t.agent || 'local' }),
      h('td', { style: 'max-width:380px;word-break:break-word' },
        resultText(t).slice(0, 180) || (t.error ? '' : '（无正文）'),
        t.error ? h('div', { class: 'err', style: 'margin-top:4px;font-size:12px', text: t.error }) : null),
      h('td', { class: 'num muted', text: safeDuration(t.duration) }),
      h('td', {}, canCancel ? h('button', {
        type: 'button', class: 'btn btn-sm btn-danger',
        dataset: { cancelTask: t.taskId, agentName: t.agent || 'local' },
        text: '取消',
      }) : '—'));
    if (t.taskId === highlightedTaskId) tr.style.background = 'var(--accent-soft)';
    tbody.appendChild(tr);
  }
}

async function loadTasks() {
  try {
    // Backend list endpoint filters by `agent` (default 'local'); query each known agent and merge.
    const results = await Promise.allSettled(
      knownAgents.map((a) => api.jget(`/a2a/tasks?limit=50&agent=${encodeURIComponent(a)}`)),
    );
    const byId = new Map();
    for (const r of results) {
      if (r.status !== 'fulfilled') continue;
      for (const t of r.value.tasks || []) byId.set(t.taskId, t);
    }
    allTasks = Array.from(byId.values());
    renderTaskRows();
  } catch (e) {
    clearEl($('taskRows'));
    $('taskRows').appendChild(h('tr', {}, h('td', { colspan: 6, class: 'err', text: `任务加载失败：${e.message}` })));
  }
}

async function loadStats() {
  const box = $('statsBox');
  try {
    const s = await api.jget('/a2a/stats');
    const n = a2aCounts(s);
    const items = [
      ['已提交', n.submitted], ['已完成', n.completed], ['失败', n.failed],
      ['超时', n.timed_out], ['已取消', n.cancelled], ['幂等冲突', n.conflicts],
    ];
    clearEl(box);
    for (const [label, value] of items) {
      box.appendChild(h('div', { class: 'kpi-card' },
        h('div', { class: 'kpi-label', text: label }),
        h('div', { class: 'kpi-val', text: String(value) })));
    }
  } catch (e) {
    clearEl(box);
    box.appendChild(h('div', { class: 'err', text: `统计加载失败：${e.message}` }));
  }
}

async function refreshAll() {
  await Promise.allSettled([loadTasks(), loadStats()]);
}

$('submitForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const content = $('promptInput').value.trim();
  if (!content) {
    showToast('请输入消息内容', true);
    $('promptInput').focus();
    return;
  }
  const agent = $('agentSel').value || 'local';
  const taskId = $('taskIdInput').value.trim() || undefined;
  const btn = $('submitBtn');
  btn.disabled = true;
  showToast('正在提交 A2A 任务…');
  try {
    const r = await api.jpost(`/a2a/messages?agent=${encodeURIComponent(agent)}`, { message: content, task_id: taskId });
    highlightedTaskId = r.taskId;
    showToast(`任务已提交：${r.taskId} · 状态 ${r.state || 'submitted'}`);
    if (r.taskId) $('taskIdInput').value = r.taskId;
    $('promptInput').value = '';
    await refreshAll();
  } catch (err) {
    showToast(`提交失败：${err.message}`, true);
  } finally {
    btn.disabled = false;
  }
});

$('newTaskIdBtn').addEventListener('click', () => {
  $('taskIdInput').value = '';
  $('promptInput').focus();
});

$('refreshBtn').addEventListener('click', refreshAll);
$('stateFilter').addEventListener('change', renderTaskRows);

$('taskRows').addEventListener('click', async (e) => {
  const btn = e.target.closest('button[data-cancel-task]');
  if (!btn) return;
  btn.disabled = true;
  try {
    const qAgent = `?agent=${encodeURIComponent(btn.dataset.agentName || 'local')}`;
    await api.jpost(`/a2a/tasks/${encodeURIComponent(btn.dataset.cancelTask)}/cancel${qAgent}`, {});
    await refreshAll();
  } catch (err) {
    showToast(`取消任务失败：${err.message}`, true);
    btn.disabled = false;
  }
});

initSharedChrome();
loadAgents();
loadCard();
refreshAll();
setInterval(() => {
  // Keep original optimization: pause polling while browser tab is hidden.
  if (!document.hidden) refreshAll();
}, 4000);
