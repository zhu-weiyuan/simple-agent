// Right-hand runtime inspector: background jobs, user memories, costs/budgets and session events.
import { $, h, clearEl } from '../lib/dom.js';
import { fmtMoney, fmtNum, safeInt } from '../lib/page-common.js';

export function createInspector({ api, getSessionId, onToast }) {
  let open = false;
  let activeTab = 'jobs';

  const panel = $('inspector');
  const body = $('inspectorBody');

  function setOpen(next) {
    open = next;
    panel.classList.toggle('collapsed', !open);
    $('inspectorBtn')?.classList.toggle('btn-primary', open);
    if (open) loadTab();
  }

  function note(text, cls = 'muted') {
    clearEl(body);
    body.appendChild(h('div', { class: cls, style: 'padding:8px 2px', text }));
  }

  function renderJobs(jobs, scopeSid) {
    clearEl(body);
    body.appendChild(h('div', { class: 'muted', style: 'margin-bottom:10px;font-size:11.5px', text: scopeSid ? `当前会话：${scopeSid}` : '显示全局最近任务（对话结束后后台持久化/长任务会出现在这里）' }));
    if (!jobs.length) {
      note('当前没有后台任务记录');
      return;
    }
    for (const job of jobs) {
      const canCancel = ['queued', 'running', 'cancel_requested'].includes(job.status);
      const sid = job.session_id || scopeSid || '';
      const outputBox = h('pre', { class: 'raw-block hidden', style: 'margin-top:8px;font-size:11px;max-height:160px' });
      const card = h('div', { class: 'mini-card' },
        h('div', { class: 'mini-card-title' },
          h('span', { class: `tag ${job.status === 'completed' ? 'ok' : canCancel ? 'warn' : 'accent'}`, text: job.status }),
          h('span', { class: 'muted', text: job.tool_name || 'job' })),
        h('div', {}, h('code', { style: 'font-size:11px;word-break:break-all', text: job.job_id })),
        h('div', { style: 'display:flex;gap:6px;margin-top:8px;flex-wrap:wrap' },
          canCancel ? h('button', {
            type: 'button', class: 'btn btn-sm btn-danger',
            onclick: async (e) => {
              const btn = e.currentTarget;
              btn.disabled = true;
              try {
                await api.jpost(`/api/jobs/${encodeURIComponent(job.job_id)}/cancel?session_id=${encodeURIComponent(sid)}`, {});
                loadTab();
              } catch (err) {
                btn.disabled = false;
                onToast?.(`取消任务失败：${err.message}`);
              }
            },
            text: '取消任务',
          }) : null,
          h('button', {
            type: 'button', class: 'btn btn-sm',
            disabled: !sid,
            title: sid ? '读取后台任务输出' : '该任务缺少 session_id，无法读取会话级输出',
            onclick: async (e) => {
              const btn = e.currentTarget;
              if (!outputBox.classList.contains('hidden')) {
                outputBox.classList.add('hidden');
                btn.textContent = '查看输出';
                return;
              }
              try {
                const q = sid ? `?session_id=${encodeURIComponent(sid)}` : '';
                const r = await api.apiFetch(`/api/jobs/${encodeURIComponent(job.job_id)}/output${q}`);
                if (!r.ok) throw new Error(`HTTP ${r.status}`);
                const ct = r.headers.get('content-type') || '';
                const data = ct.includes('application/json') ? await r.json() : await r.text();
                outputBox.textContent = typeof data === 'string' ? data : JSON.stringify(data, null, 2);
                outputBox.classList.remove('hidden');
                btn.textContent = '收起输出';
              } catch (err) {
                btn.textContent = '读取失败，点重试';
                onToast?.(`读取输出失败：${err.message}`);
              }
            },
            text: '查看输出',
          })),
        outputBox);
      body.appendChild(card);
    }
  }

  async function loadTab() {
    if (!open) return;
    const sid = getSessionId();
    try {
      if (activeTab === 'jobs') {
        note('加载后台任务中…');
        const url = sid ? `/api/jobs?session_id=${encodeURIComponent(sid)}&limit=20` : '/api/jobs?limit=20';
        const data = await api.jget(url);
        renderJobs(data.jobs || [], sid);
      } else if (activeTab === 'memories') {
        note('加载用户长期记忆…');
        const data = await api.jget('/api/memories?limit=50');
        const mems = data.memories || [];
        clearEl(body);
        body.appendChild(h('div', { class: 'muted', style: 'margin-bottom:10px;font-size:11.5px', text: `共 ${data.total ?? mems.length} 条当前用户长期记忆（user_id 服务端硬隔离）` }));
        if (!mems.length) { note('暂无长期记忆。进行几轮包含个人偏好的对话后系统会异步提炼。'); return; }
        for (const m of mems) {
          const content = m.content || m.text || m.fact || m.summary || JSON.stringify(m);
          body.appendChild(h('div', { class: 'mini-card' },
            h('div', { class: 'mini-card-title' },
              h('span', { class: 'tag accent', text: m.category || m.type || m.kind || 'memory' }),
              m.importance != null ? h('span', { class: 'muted', text: `重要度 ${m.importance}` }) : null),
            h('div', { style: 'white-space:pre-wrap;word-break:break-word', text: String(content) })));
        }
      } else if (activeTab === 'costs') {
        note('加载成本与预算…');
        const [costs, budgets] = await Promise.all([
          api.jget('/api/costs'),
          api.jget('/api/budgets').catch(() => null),
        ]);
        clearEl(body);
        body.appendChild(h('div', { class: 'mini-card' },
          h('div', { class: 'mini-card-title', text: '全局模型调用成本' }),
          h('div', { style: 'font-size:18px;font-weight:700;margin:4px 0', text: fmtMoney(costs.total_cost, costs.currency) }),
          h('div', { class: 'muted', text: `${fmtNum(costs.total_tokens)} tokens · ${fmtNum(costs.request_count)} 次请求 · 计价版本 ${costs.price_version || '–'}` })));
        const byModel = Object.entries(costs.by_model || {});
        for (const [model, d] of byModel) {
          body.appendChild(h('div', { class: 'mini-card' },
            h('div', { class: 'mini-card-title', text: model }),
            h('div', { class: 'muted', text: `${fmtMoney(d.total_cost ?? d.cost, costs.currency)} · ${fmtNum(d.total_tokens ?? d.tokens)} tokens · ${safeInt(d.request_count ?? d.requests)} 次` })));
        }
        if (budgets) {
          body.appendChild(h('div', { class: 'mini-card' },
            h('div', { class: 'mini-card-title', text: '租户预算策略' }),
            h('div', { class: 'muted', text: `策略：${budgets.policy || '–'} · ${budgets.enabled ? '已启用预算限制' : '未配置租户预算阈值'} · 告警阈值 ${(budgets.alert_threshold ?? '–')}` })));
        }
      } else if (activeTab === 'events') {
        if (!sid) {
          note('当前是新对话，尚未获得 session_id。发出第一条消息拿到会话 ID 后即可查看事件链路。');
          return;
        }
        note('加载会话事件…');
        const data = await api.jget(`/api/sessions/${encodeURIComponent(sid)}/events?limit=30`);
        const events = data.events || [];
        clearEl(body);
        body.appendChild(h('div', { class: 'muted', style: 'margin-bottom:10px;font-size:11.5px', text: `会话 ${sid} 最近事件（按时间倒序）` }));
        if (!events.length) { note('暂无事件记录'); return; }
        for (const ev of events.slice().reverse()) {
          const payload = ev.payload || {};
          const detail = payload.tool_name || payload.error_code || payload.stop_reason || payload.artifact_id || '';
          body.appendChild(h('div', { class: 'mini-card' },
            h('div', { class: 'mini-card-title' },
              h('span', { class: 'tag', text: ev.type || 'event' }),
              h('code', { class: 'muted', style: 'font-size:10px', text: (ev.trace_id || '').slice(0, 12) })),
            h('div', { class: 'muted', style: 'word-break:break-all', text: String(detail) })));
        }
      }
    } catch (e) {
      note(`加载失败：${e.message}`, 'err');
    }
  }

  $('inspectorTabs').addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-tab]');
    if (!btn) return;
    activeTab = btn.dataset.tab;
    $('inspectorTabs').querySelectorAll('.inspector-tab').forEach((b) => b.classList.toggle('active', b === btn));
    loadTab();
  });
  $('inspectorRefresh').addEventListener('click', loadTab);
  $('inspectorClose').addEventListener('click', () => setOpen(false));
  $('inspectorBtn').addEventListener('click', () => setOpen(!open));

  return {
    open: () => setOpen(true),
    close: () => setOpen(false),
    refresh: () => { if (open) loadTab(); },
  };
}
