// Observability dashboard page controller (ES module, no global window handlers).
import { $, h, clearEl, svgIcon } from './lib/dom.js';
import { createApiClient } from './lib/api.js';
import {
  initSharedChrome, safeNumber, fmtNum, fmtMoney, statusTagClass,
  stateLabelCn, resultText, a2aCounts,
} from './lib/page-common.js';

const AUTH_KEY = 'sa_auth';

function getAuth() {
  try { return JSON.parse(localStorage.getItem(AUTH_KEY) || 'null'); } catch { return null; }
}
const api = createApiClient({ getAuth });
// Also pass X-API-Key when configured by operators in localStorage (legacy behavior).
const rawFetch = api.apiFetch;
api.apiFetch = (url, opts = {}) => {
  const key = localStorage.getItem('sa_key');
  if (key) {
    const headers = new Headers(opts.headers || {});
    headers.set('X-API-Key', key);
    opts = { ...opts, headers };
  }
  return rawFetch(url, opts);
};

async function tget(url) {
  const r = await api.apiFetch(url, { cache: 'no-store' });
  if (!r.ok) throw new Error(`${url} → ${r.status}`);
  return r.text();
}

let cpuHist = [];
let memHist = [];
const MAX_POINTS = 60;
let paused = false;
let ticking = false;

let runtimeSession = new URLSearchParams(location.search).get('session_id') || '';

function setDot(id, kind) {
  const el = $(id);
  if (el) el.className = `dot ${kind}`;
}

function kpiCard(label, val, sub) {
  return h('div', { class: 'kpi-card' },
    h('div', { class: 'kpi-label', text: label }),
    h('div', { class: 'kpi-val', text: val }),
    h('div', { class: 'kpi-sub', text: sub || '' }));
}

function drawSpark(svgEl, data) {
  if (!svgEl) return;
  clearEl(svgEl);
  if (!data.length) return;
  const W = 600, H = 120, mx = Math.max(...data, 1);
  const step = W / Math.max(data.length - 1, 1);
  const pts = data.map((v, i) => `${(i * step).toFixed(1)},${(H - (v / mx) * (H - 8) - 4).toFixed(1)}`);
  const lineD = `M${pts.join(' L')}`;
  const areaD = `${lineD} L ${W} ${H} L 0 ${H} Z`;
  const ns = 'http://www.w3.org/2000/svg';
  const area = document.createElementNS(ns, 'path');
  area.setAttribute('class', 'area');
  area.setAttribute('d', areaD);
  const line = document.createElementNS(ns, 'path');
  line.setAttribute('d', lineD);
  svgEl.append(area, line);
}

function stateBadge(state, labelOverride) {
  return h('span', { class: `tag ${statusTagClass(state)}`, text: labelOverride || state || '未知' });
}

function renderHealth(health) {
  const data = health || {};
  const healthOk = data.ok !== false;
  const failedChecks = Object.entries(data.checks || {})
    .filter(([, c]) => c && c.required && c.status === 'error')
    .map(([name]) => name.toUpperCase());
  setDot('healthDot', healthOk ? (failedChecks.length ? 'warn' : 'ok') : 'warn');
  $('statusText').textContent = `${healthOk ? '运行中' : '降级运行'}${failedChecks.length ? ` · ${failedChecks.join('、')} 异常` : ''} · v${data.version || '?'} · 已运行 ${Math.floor((data.uptime_seconds || 0) / 60)} 分`;

  const sess = data.sessions || {}, reqs = data.requests || {};
  const total = reqs.total || 0, errs = reqs.errors || 0;
  const errRate = total ? `${((errs / total) * 100).toFixed(1)}%` : '0%';
  clearEl($('kpis'));
  $('kpis').append(
    kpiCard('总请求数', fmtNum(total), `累计错误 ${fmtNum(errs)}`),
    kpiCard('请求错误率', errRate, !healthOk ? '健康检查降级' : (errs > 0 ? '存在失败请求' : '状态健康')),
    kpiCard('活跃会话', fmtNum(sess.active_sessions ?? '–'), `会话上限 ${fmtNum(sess.max_sessions ?? '–')}`),
    kpiCard('在途请求', fmtNum(data.inflight), '正在处理中'),
  );

  const sys = data.system || {};
  if (sys.cpu_percent != null) {
    cpuHist = [...cpuHist, sys.cpu_percent].slice(-MAX_POINTS);
    memHist = [...memHist, sys.memory_percent || 0].slice(-MAX_POINTS);
    drawSpark($('cpuChart'), cpuHist);
    $('cpuNow').textContent = `${Number(sys.cpu_percent).toFixed(0)}%`;
    $('memNow').textContent = `${Number(sys.memory_percent || 0).toFixed(0)}% (${sys.memory_used_gb ?? '–'} GB)`;
  }

  const llm = data.llm || {};
  const llmReady = llm.status === 'ok' || (llm.reachable && !llm.error && !llm.reason);
  const llmLabel = llmReady ? '就绪' : (llm.reachable ? '服务可达但不可用' : '不可达');
  clearEl($('llmInfo'));
  $('llmInfo').append(
    h('div', { style: 'display:flex;align-items:center;gap:8px;flex-wrap:wrap' },
      h('span', { class: `dot ${llmReady ? 'ok' : 'bad'}` }),
      h('strong', { text: llmLabel }),
      h('span', { class: 'tag', text: llm.model || '未知模型' })),
    h('div', { class: 'muted', style: 'margin-top:6px;word-break:break-all;font-size:12px', text: llm.base_url || '未配置地址' }),
    llm.latency_ms != null ? h('div', { class: 'muted', style: 'font-size:12px', text: `延迟 ${llm.latency_ms} ms` }) : null,
    (llm.reason || llm.error) && ![llm.reason, llm.error].every((v) => !v || v === 'null' || v === 'None')
      ? h('div', { class: 'err', style: 'font-size:12px;margin-top:4px', text: [llm.reason, llm.error].filter((v) => v && v !== 'null' && v !== 'None').join(' · ') })
      : null,
  );
}

function renderCosts(c) {
  const tbody = $('costBody');
  clearEl(tbody);
  const rows = Object.entries(c.by_model || {});
  if (!rows.length) {
    tbody.appendChild(h('tr', {}, h('td', { colspan: 4, class: 'muted', text: '暂无成本记录（发起对话后自动统计）' })));
  } else {
    for (const [model, d] of rows) {
      tbody.appendChild(h('tr', {},
        h('td', { text: model }),
        h('td', { class: 'num', text: fmtNum(d.request_count ?? d.requests) }),
        h('td', { class: 'num', text: fmtNum(d.total_tokens ?? d.tokens) }),
        h('td', { class: 'num', text: fmtMoney(d.total_cost ?? d.cost, c.currency) })));
    }
  }
  $('costMeta').textContent = `合计 ${fmtMoney(c.total_cost, c.currency)} · ${fmtNum(c.total_tokens)} tokens · ${fmtNum(c.request_count)} 次调用 · 计价版本 ${c.price_version || '暂无'}`;
}

function renderTools(t, health) {
  const tools = t.tools || [];
  $('toolCount').textContent = `${tools.length} 个工具`;
  clearEl($('toolsList'));
  if (!tools.length) {
    $('toolsList').appendChild(h('span', { class: 'muted', text: '未注册工具' }));
  } else {
    for (const x of tools) {
      const resilience = x.resilience || {};
      const state = resilience.state || 'closed';
      const failures = Math.round(safeNumber(resilience.consecutive_failures, 0) || 0);
      $('toolsList').appendChild(h('div', { class: 'tool-item' },
        h('div', { class: 'tool-item-head' },
          h('span', { class: 'tag accent', text: x.name }),
          h('span', { class: `dot ${state === 'closed' ? 'ok' : state === 'half_open' ? 'warn' : 'bad'}` }),
          h('span', { text: `${stateLabelCn(state)}（连续瞬态失败 ${failures}）` })),
        h('div', { class: 'tool-item-desc', text: x.description || '' }),
        h('div', { class: 'tool-item-meta' },
          h('span', { text: `权限：${x.permission_level || 'allow'}` }))));
    }
  }
  const policy = t.policy || (health && health.tool_resilience && health.tool_resilience.policy) || {};
  const openTools = tools.filter((x) => (x.resilience?.state || 'closed') !== 'closed');
  const openText = openTools.length
    ? openTools.map((x) => `${x.name}（${x.resilience.state}）`).join('、')
    : '无，所有工具熔断器均处于 CLOSED';
  clearEl($('toolResilience'));
  $('toolResilience').append(
    h('div', { text: `默认执行超时：${policy.timeout_seconds ?? '–'} 秒 · 只读工具最大自动重试：${policy.max_retries ?? '–'} 次` }),
    h('div', { style: 'margin-top:6px', text: `非闭合熔断器：${openText}` }),
    h('div', { class: 'muted', style: 'margin-top:8px;font-size:12px', text: '策略说明：仅安全的只读工具会在瞬态故障时自动重试；写入或需确认工具绝不自动重放。连续瞬态失败打开独立熔断器（CLOSED → OPEN → HALF_OPEN），半开窗口仅放行一次探测请求，防止并发探测打挂下游。' }));
}

async function renderRuntime() {
  const hint = $('runtimeHint'), tbody = $('jobRows'), evBox = $('runtimeEvents');
  clearEl(tbody);
  clearEl(evBox);
  try {
    const url = runtimeSession
      ? `/api/jobs?session_id=${encodeURIComponent(runtimeSession)}&limit=15`
      : '/api/jobs?limit=15';
    const jobsPromise = api.jget(url);
    const eventsPromise = runtimeSession
      ? api.jget(`/api/sessions/${encodeURIComponent(runtimeSession)}/events?limit=15`)
      : Promise.resolve({ events: [] });
    const [jobData, eventData] = await Promise.all([jobsPromise, eventsPromise]);
    hint.textContent = runtimeSession
      ? `当前筛选会话：${runtimeSession}（可查看该会话的后台任务与带 trace_id 的事件链路）`
      : '未筛选会话，显示全局最近后台任务；输入 session_id 可查看该会话的事件链路。';
    const jobs = jobData.jobs || [];
    if (!jobs.length) {
      tbody.appendChild(h('tr', {}, h('td', { colspan: 5, class: 'muted', text: runtimeSession ? '当前会话暂无后台任务' : '暂无后台任务（可在后台工具执行时查看）' })));
    } else {
      for (const job of jobs) {
        const canCancel = ['queued', 'running', 'cancel_requested'].includes(job.status);
        const sid = job.session_id || runtimeSession;
        tbody.appendChild(h('tr', {},
          h('td', {}, h('code', { text: String(job.job_id).slice(0, 20) })),
          h('td', {}, stateBadge(job.status, stateLabelCn(job.status))),
          h('td', { text: job.tool_name || '–' }),
          h('td', { text: job.started_at ? new Date(job.started_at * 1000).toLocaleTimeString() : '等待中' }),
          h('td', {}, canCancel ? h('button', {
            type: 'button', class: 'btn btn-sm btn-danger',
            dataset: { jobCancel: job.job_id, sessionId: sid || '' },
            text: '取消任务',
          }) : '—')));
      }
    }
    const events = eventData.events || [];
    if (runtimeSession) {
      if (!events.length) {
        evBox.textContent = '当前会话还没有事件记录';
      } else {
        for (const ev of events.slice().reverse()) {
          const payload = ev.payload || {};
          const detail = payload.error_code || payload.artifact_id || payload.stop_reason || '';
          evBox.appendChild(h('div', { class: 'event-row' },
            h('span', { class: 'tag', text: ev.type }),
            h('code', { class: 'muted', text: ev.trace_id || '-' }),
            h('span', { text: `${payload.tool_name || ''} ${detail}`.trim() })));
        }
      }
    } else {
      evBox.textContent = '筛选具体会话后可查看会话事件链路。';
    }
  } catch (e) {
    hint.textContent = `运行时信息加载失败：${e.message}`;
    hint.classList.add('err');
    setTimeout(() => hint.classList.remove('err'), 4000);
  }
}

async function renderA2A() {
  const tbody = $('a2aRows');
  clearEl(tbody);
  const a = await api.jget('/a2a/tasks?limit=5');
  const rows = a.tasks || [];
  if (!rows.length) {
    tbody.appendChild(h('tr', {}, h('td', { colspan: 4, class: 'muted', text: '暂无 A2A 任务' })));
  } else {
    for (const t of rows) {
      tbody.appendChild(h('tr', {},
        h('td', {}, h('code', { text: String(t.taskId || '').slice(0, 16) })),
        h('td', {}, stateBadge(t.state)),
        h('td', { style: 'max-width:280px;word-break:break-all', text: `${resultText(t).slice(0, 90)}${t.error ? ' · ' + t.error : ''}` }),
        h('td', { class: 'num', text: safeNumber(t.duration) == null ? '-' : `${safeNumber(t.duration).toFixed(1)}s` })));
    }
  }
  try {
    const st = await api.jget('/a2a/stats');
    const n = a2aCounts(st);
    $('a2aMeta').textContent = `已提交 ${n.submitted} · 已完成 ${n.completed} · 失败 ${n.failed} · 超时 ${n.timed_out} · 已取消 ${n.cancelled}`;
  } catch {
    $('a2aMeta').textContent = 'A2A 统计暂不可用';
  }
}

async function tick() {
  if (paused || ticking) return;
  ticking = true;
  try {
    const results = await Promise.allSettled([
      api.jget('/api/health'),
      api.jget('/api/costs'),
      api.jget('/api/tools'),
      renderRuntime(),
      renderA2A(),
      tget('/api/metrics'),
    ]);
    const [healthR, costR, toolsR, , a2aR, metricsR] = results;
    try {
      if (healthR.status === 'fulfilled') {
        renderHealth(healthR.value);
      } else {
        setDot('healthDot', 'bad');
        $('statusText').textContent = `健康接口异常：${healthR.reason?.message || ''}`;
      }
    } catch (err) {
      $('statusText').textContent = `健康面板渲染异常：${err.message || err}`;
    }
    try {
      if (toolsR.status === 'fulfilled') renderTools(toolsR.value, healthR.status === 'fulfilled' ? healthR.value : null);
      else $('toolsList').textContent = `工具接口异常：${toolsR.reason?.message || ''}`;
    } catch (err) {
      $('toolsList').textContent = `工具面板渲染异常：${err.message || err}`;
    }
    try {
      if (costR.status === 'fulfilled') renderCosts(costR.value);
      else $('costMeta').textContent = `成本接口异常：${costR.reason?.message || ''}`;
    } catch (err) {
      $('costMeta').textContent = `成本面板渲染异常：${err.message || err}`;
    }
    if (a2aR.status === 'rejected') $('a2aMeta').textContent = `A2A 加载失败：${a2aR.reason?.message || ''}`;
    $('rawMetrics').textContent = metricsR.status === 'fulfilled'
      ? metricsR.value
      : `/api/metrics: ${metricsR.reason?.message || ''}`;
    $('lastUpdate').textContent = `更新于 ${new Date().toLocaleTimeString()}`;
  } finally {
    ticking = false;
  }
}

$('pauseBtn').addEventListener('click', () => {
  paused = !paused;
  $('pauseBtn').textContent = paused ? '继续轮询' : '暂停轮询';
  if (!paused) tick();
});

$('runtimeFilterForm').addEventListener('submit', (e) => {
  e.preventDefault();
  runtimeSession = $('runtimeSessionInput').value.trim();
  const url = new URL(location.href);
  if (runtimeSession) url.searchParams.set('session_id', runtimeSession);
  else url.searchParams.delete('session_id');
  history.replaceState(null, '', url);
  void renderRuntime();
  tick();
});

$('runtimeClear').addEventListener('click', () => {
  runtimeSession = '';
  $('runtimeSessionInput').value = '';
  const url = new URL(location.href);
  url.searchParams.delete('session_id');
  history.replaceState(null, '', url);
  void renderRuntime();
  tick();
});

$('jobRows').addEventListener('click', async (e) => {
  const btn = e.target.closest('button[data-job-cancel]');
  if (!btn) return;
  const jobId = btn.dataset.jobCancel;
  const sid = btn.dataset.sessionId || runtimeSession;
  btn.disabled = true;
  btn.textContent = '取消中…';
  try {
    await api.jpost(`/api/jobs/${encodeURIComponent(jobId)}/cancel?session_id=${encodeURIComponent(sid)}`, {});
  } catch (err) {
    alert(`取消后台任务失败：${err.message}`);
  } finally {
    tick();
  }
});

initSharedChrome();
$('runtimeSessionInput').value = runtimeSession;
tick();
setInterval(() => {
  if (!document.hidden) tick();
}, 3000);
