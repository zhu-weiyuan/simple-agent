// SimpleAgent chat console orchestrator (ES module).
// All conversation state lives in the pure run-queue store; DOM containers are
// kept per viewKey so background streams never write into another session's view.

import { $, h, clearEl, svgIcon, makeUuid, formatTime, downloadJson } from '../lib/dom.js';
import { createApiClient } from '../lib/api.js';
import { createSseParser } from '../lib/sse.js';
import { createRunQueueStore, resolveAbortOutcome } from '../lib/session-queue.js';
import { initSharedChrome, applyTheme } from '../lib/page-common.js';
import { resampleToPcm16, concatInt16Arrays, mergeTranscript } from '../lib/audio.js';
import { createI18n } from './i18n.js';
import {
  friendlySseError, createWelcomeBlock, appendUserMessage,
  appendStaticAssistantMessage, appendSystemMessage, createRunBubble,
} from './message-view.js';
import { createInspector } from './inspector.js';

const AUTH_KEY = 'sa_auth';
const SID_KEY = 'sa_session_id';
const LANG_KEY = 'lang';
const MAX_MESSAGE_LENGTH = 4000;
const REQUEST_TIMEOUT_MS = 3600000;
const STREAM_IDLE_TIMEOUT_MS = 3600000;

const i18n = createI18n(localStorage.getItem(LANG_KEY) || 'cn');
const store = createRunQueueStore();

let auth = null;
let sessionsCache = [];
let currentViewKey = null;
let sidebarOpen = window.innerWidth > 860;
const viewDoms = new Map();
const pumpRunningViews = new Set();
const liveControllers = new Set();
let authRedirectInFlight = false;

const inputEl = $('user-input');
const sendBtn = $('send-btn');
const sendLabel = $('send-label');
const scroller = $('chat');
let stickToBottom = true;

const api = createApiClient({
  getAuth: () => auth,
  onUnauthorized: () => handleSessionExpired(),
});

// ── Auth persistence ──────────────────────────────────────────
function loadAuth() {
  try { auth = JSON.parse(localStorage.getItem(AUTH_KEY) || 'null'); } catch { auth = null; }
  // Legacy cache without JWT causes 401 when API_KEYS is enabled.
  if (!auth?.user_id || !auth?.token) {
    auth = null;
    localStorage.removeItem(AUTH_KEY);
  }
  return auth;
}

function saveAuth(a) {
  auth = a;
  localStorage.setItem(AUTH_KEY, JSON.stringify(a));
}

function clearAuth() {
  auth = null;
  localStorage.removeItem(AUTH_KEY);
  localStorage.removeItem(SID_KEY);
}

function abortAllLiveStreams() {
  for (const ctrl of liveControllers) {
    try { ctrl.abort(); } catch { /* ignore */ }
  }
  liveControllers.clear();
  store.resetAll();
}

function showAuthOverlay(message = '') {
  $('authOverlay').classList.remove('hidden');
  $('authError').textContent = message;
  setTimeout(() => $('authUsername').focus(), 30);
}

function hideAuthOverlay() {
  $('authOverlay').classList.add('hidden');
  $('authError').textContent = '';
}

function handleSessionExpired() {
  if (authRedirectInFlight) return;
  if ($('authOverlay').classList.contains('hidden')) {
    authRedirectInFlight = true;
    clearAuth();
    abortAllLiveStreams();
    resetViewDoms();
    renderUserBadge();
    renderSessionList();
    showAuthOverlay('登录状态已过期或令牌失效，请重新登录。');
    setTimeout(() => { authRedirectInFlight = false; }, 800);
  } else {
    clearAuth();
  }
}

function renderUserBadge() {
  if (auth) {
    $('userBadge').style.display = 'flex';
    $('userName').textContent = auth.username || auth.user_id;
    $('userAvatar').textContent = (auth.username || '?').slice(0, 1).toUpperCase();
  } else {
    $('userBadge').style.display = 'none';
  }
}

// ── Per-view DOM containers (never cross-write) ───────────────
function getViewDom(viewKey) {
  let vd = viewDoms.get(viewKey);
  if (!vd) {
    const welcomeEl = createWelcomeBlock(i18n.t);
    const thread = h('div', { class: 'chat-thread' }, welcomeEl);
    const root = h('div', { class: 'chat-view', dataset: { viewKey }, style: 'display:none' }, thread);
    $('chat').appendChild(root);
    vd = { viewKey, root, thread, welcomeEl, transcript: [], loaded: false };
    viewDoms.set(viewKey, vd);
  }
  return vd;
}

function renderWelcomeInto(vd) {
  vd.thread.replaceChildren();
  vd.welcomeEl = createWelcomeBlock(i18n.t);
  vd.thread.appendChild(vd.welcomeEl);
  vd.transcript = [];
  vd.loaded = true;
}

function resetViewDoms() {
  $('chat').replaceChildren();
  viewDoms.clear();
  currentViewKey = null;
}

function hideWelcome(vd) {
  if (vd.welcomeEl) vd.welcomeEl.classList.add('hidden');
}

function isNearBottom() {
  return scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 140;
}

function scrollBottom(force = false) {
  if (force || stickToBottom) {
    scroller.scrollTop = scroller.scrollHeight;
    if (force) stickToBottom = true;
  }
}

scroller.addEventListener('scroll', () => {
  stickToBottom = isNearBottom();
});

function appendUserInView(viewKey, text, opts = {}) {
  const vd = getViewDom(viewKey);
  hideWelcome(vd);
  const stick = isNearBottom() || viewKey === currentViewKey && vd.transcript.length === 0;
  appendUserMessage(vd.thread, text, opts);
  vd.transcript.push({ role: 'user', content: text, timestamp: new Date().toISOString() });
  if (viewKey === currentViewKey) scrollBottom(stick || true);
}

function pushAssistantTranscript(vd, ui) {
  for (const seg of ui.getSegments()) {
    if (seg.trim()) vd.transcript.push({ role: 'assistant', content: seg.trim(), timestamp: new Date().toISOString() });
  }
}

// ── View switching ────────────────────────────────────────────
function showView(viewKey) {
  currentViewKey = viewKey;
  store.ensureView(viewKey);
  const vd = getViewDom(viewKey);
  for (const [k, item] of viewDoms) {
    item.root.style.display = k === viewKey ? '' : 'none';
  }
  const rec = store.getView(viewKey);
  if (rec?.sessionId) localStorage.setItem(SID_KEY, rec.sessionId);
  else localStorage.removeItem(SID_KEY);

  const hasMessages = vd.thread.querySelectorAll('.msg-row').length > 0;
  if (vd.welcomeEl) vd.welcomeEl.classList.toggle('hidden', hasMessages);

  updateSubheader();
  updateComposerState();
  renderPendingPanel();
  renderSessionList();
  stickToBottom = true;
  requestAnimationFrame(() => { scroller.scrollTop = scroller.scrollHeight; });
}

async function openSession(sid, { forceReload = false } = {}) {
  if (!sid) return;
  const existingRec = store.findViewBySession(sid);
  const viewKey = existingRec ? existingRec.viewKey : sid;
  store.ensureView(viewKey);
  store.bindSessionId(viewKey, sid);
  const vd = getViewDom(viewKey);

  showView(viewKey);
  setSidebarOpen(false);
  inputEl.focus();

  const rec = store.getView(viewKey);
  if (rec?.activeRun && vd.thread.querySelectorAll('.msg-row').length > 0) return;
  if (vd.loaded && !forceReload) return;

  try {
    const data = await api.jget(`/api/session/${encodeURIComponent(sid)}`);
    // Do not clobber if user already started chatting in this view meanwhile.
    if (store.getView(viewKey)?.activeRun || vd.thread.querySelectorAll('.msg-row').length > 0) {
      vd.loaded = true;
      return;
    }
    const msgs = data.messages || [];
    vd.loaded = true;
    vd.transcript = [];
    if (!msgs.length) {
      renderWelcomeInto(vd);
      showView(viewKey);
      return;
    }
    vd.thread.replaceChildren();
    hideWelcome(vd);
    for (const m of msgs) {
      if (m.role === 'assistant') {
        appendStaticAssistantMessage(vd.thread, m.content || '', { t: i18n.t });
        vd.transcript.push({ role: 'assistant', content: m.content || '' });
      } else if (m.role === 'user') {
        appendUserMessage(vd.thread, m.content || '', { timeText: '' });
        vd.transcript.push({ role: 'user', content: m.content || '' });
      }
    }
    if (viewKey === currentViewKey) {
      requestAnimationFrame(() => { scroller.scrollTop = scroller.scrollHeight; });
      renderSessionList();
    }
  } catch (e) {
    appendSystemMessage(vd.thread, `无法加载会话历史：${e.message}`);
    vd.loaded = true;
  }
}

function newChat(silent = false) {
  const viewKey = makeUuid('draft');
  store.ensureView(viewKey);
  const vd = getViewDom(viewKey);
  renderWelcomeInto(vd);
  showView(viewKey);
  setSidebarOpen(window.innerWidth > 860);
  if (!silent) inputEl.focus();
}

function clearCurrentChat() {
  // Mirror original contract: "清空对话" detaches from previous session and starts fresh.
  newChat(true);
  appendSystemMessage(getViewDom(currentViewKey).thread, '已开启新的会话上下文，历史记录仍保留在左侧列表中。');
  inputEl.focus();
}

// ── Sidebar & session list ────────────────────────────────────
function setSidebarOpen(open) {
  sidebarOpen = open;
  $('sidebar').classList.toggle('collapsed', !open);
  $('sidebarBackdrop').classList.toggle('show', open && window.innerWidth <= 860);
}

function sessionTitle(s) {
  if (s?.title && String(s.title).trim()) return String(s.title).trim();
  return `会话 ${String(s?.session_id || '').replace(/^sess-/, '').slice(0, 8) || ''}`;
}

function renderSessionList() {
  const list = $('sessionList');
  clearEl(list);
  if (!sessionsCache.length) {
    list.appendChild(h('div', { class: 'session-empty', text: '暂无历史会话，开始对话后会自动出现在这里。' }));
    return;
  }
  const activeSid = store.getView(currentViewKey)?.sessionId || null;
  for (const s of sessionsCache) {
    const sid = s.session_id;
    const running = !!store.findViewBySession(sid)?.activeRun;
    const item = h('div', { class: `session-item${sid === activeSid ? ' active' : ''}`, dataset: { sessionId: sid }, role: 'button', tabindex: '0' },
      h('div', { class: 's-title-row' },
        h('div', { class: 's-title', text: sessionTitle(s), title: sessionTitle(s) }),
        running ? h('span', { class: 'running-pip', title: '该会话正在流式运行' }) : null),
      h('div', { class: 's-meta' },
        h('span', { text: formatTime(s.updated_at) }),
        h('span', { text: `${s.message_count || 0} 条` })));
    list.appendChild(item);
  }
}

async function fetchSessions() {
  try {
    const data = await api.jget('/api/sessions?limit=50');
    sessionsCache = data.sessions || [];
  } catch (e) {
    if (e.message && !e.message.includes('401')) console.warn('fetchSessions failed', e);
  }
  renderSessionList();
}

async function bootstrapSessions() {
  await fetchSessions();
  const storedSid = localStorage.getItem(SID_KEY);
  const target = (storedSid && sessionsCache.some((s) => s.session_id === storedSid))
    ? storedSid
    : sessionsCache[0]?.session_id;
  if (target) await openSession(target);
  else newChat(true);
}

// ── Composer & pending queue UI ───────────────────────────────
function updateSubheader() {
  const rec = store.getView(currentViewKey);
  const found = rec?.sessionId ? sessionsCache.find((s) => s.session_id === rec.sessionId) : null;
  $('subheaderTitle').textContent = found ? sessionTitle(found) : (rec?.sessionId ? `会话 ${rec.sessionId.slice(-8)}` : i18n.t.newSession);
  $('subheaderRunBadge').classList.toggle('hidden', !rec?.activeRun);
}

function updateComposerState() {
  const rec = store.getView(currentViewKey);
  const busy = !!rec?.activeRun;
  sendBtn.classList.toggle('busy', busy);
  sendLabel.textContent = busy ? i18n.t.stop : i18n.t.send;
  $('composerHint').textContent = busy ? i18n.t.composerHintBusy : i18n.t.composerHintIdle;
  updateSubheader();
}

function renderPendingPanel() {
  const panel = $('pendingPanel');
  if (!panel) return;
  const items = store.getPending(currentViewKey);
  const rec = store.getView(currentViewKey);
  clearEl(panel);
  if (!items.length) {
    panel.classList.add('hidden');
    return;
  }
  panel.classList.remove('hidden');
  const headBtns = h('div', { class: 'toolbar' });
  if (rec?.queuePaused) {
    headBtns.appendChild(h('button', {
      type: 'button', class: 'btn btn-sm btn-primary',
      dataset: { queueAction: 'resume' }, text: '继续发送队列',
    }));
  }
  headBtns.appendChild(h('button', {
    type: 'button', class: 'btn btn-sm btn-ghost',
    dataset: { queueAction: 'clear' }, text: '清空队列',
  }));

  panel.appendChild(h('div', { class: 'pending-head' },
    h('span', {
      text: rec?.queuePaused
        ? `待发送 ${items.length} 条 · 队列已暂停（手动中止后不会自动连发）`
        : `待发送 ${items.length} 条 · 仅属于当前会话 · 本轮结束后自动依次发送`,
    }),
    headBtns));

  const listEl = h('div', { class: 'pending-list' });
  const hasActiveRun = !!rec?.activeRun;
  const hasSid = !!(rec?.sessionId || rec?.activeRun?.sessionId);
  for (const item of items) {
    const steerDisabled = item.status !== 'queued' || !hasActiveRun || !hasSid;
    const row = h('div', { class: 'pending-item', dataset: { itemId: item.id } },
      h('div', { class: 'pending-text', text: item.text, title: item.text }),
      h('div', { class: 'pending-actions' },
        item.status === 'steering'
          ? h('span', { class: 'tag accent', text: '插话提交中…' })
          : h('button', {
              type: 'button', class: 'btn btn-sm', dataset: { steer: 'next_step' },
              disabled: steerDisabled,
              title: hasSid ? '立即插话（NEXT_STEP）：在当前工具步骤后马上注入，同一 SSE 继续跑' : '等首个流式帧返回 session_id 后即可插话',
              text: '↑ 立即',
            }),
        item.status !== 'steering' ? h('button', {
          type: 'button', class: 'btn btn-sm', dataset: { steer: 'next_turn' },
          disabled: steerDisabled,
          title: hasSid ? '接棒下一轮（NEXT_TURN）：交给当前引擎循环的下一轮处理，不新建 HTTP 请求' : '等首个流式帧返回 session_id 后即可插话',
          text: '下一轮',
        }) : null,
        item.status !== 'steering' ? h('button', {
          type: 'button', class: 'btn btn-sm btn-ghost', dataset: { removePending: '1' }, title: '从队列移除', text: '×',
        }) : null));
    listEl.appendChild(row);
  }
  panel.appendChild(listEl);
}

async function steerQueuedItem(viewKey, itemId, mode) {
  const b = store.beginSteer(viewKey, itemId);
  if (!b) return;
  if (viewKey === currentViewKey) renderPendingPanel();

  const rec = store.getView(viewKey);
  const sid = b.sessionId || rec?.sessionId || rec?.activeRun?.sessionId;
  if (!sid) {
    store.completeSteer(viewKey, itemId, false);
    if (viewKey === currentViewKey) renderPendingPanel();
    appendSystemMessage(getViewDom(viewKey).thread, '会话 ID 尚未就绪（首帧到达后即可插话），消息已保留在待发送队列中。');
    return;
  }

  try {
    await api.jpost('/api/steer', { session_id: sid, message: b.item.text, mode });
    store.completeSteer(viewKey, itemId, true);
    appendUserInView(viewKey, b.item.text, {
      interjectLabel: mode === 'next_step' ? '已插话 · 下一步立即生效' : '已插话 · 当前循环下一轮',
    });
    if (viewKey === currentViewKey) renderPendingPanel();
    inspector.refresh();
  } catch (e) {
    store.completeSteer(viewKey, itemId, false);
    const msg = e.status === 409
      ? '插话失败（409）：本轮刚好已结束。消息已放回当前会话待发送队列，将在本轮清理后自动发送。'
      : `插话失败：${e.message}（消息已保留在队列中）`;
    appendSystemMessage(getViewDom(viewKey).thread, msg);
    if (viewKey === currentViewKey) renderPendingPanel();
    // Recover queue pump if run already finished and queue is not paused.
    if (!store.getView(viewKey)?.activeRun && !store.getView(viewKey)?.queuePaused) {
      const claimed = store.claimNextQueued(viewKey);
      if (claimed) void runWithDrain(viewKey, claimed.run);
    }
  }
}

function stopCurrentRun(viewKey) {
  const info = store.requestUserStop(viewKey);
  if (!info) return;
  if (info.sessionId) {
    // Notify backend DSH loop cancellation without blocking local stream abort.
    void api.jpost('/api/cancel', { session_id: info.sessionId }).catch(() => {});
  }
  if (info.controller) info.controller.abort();
  updateComposerState();
  if (viewKey === currentViewKey) renderPendingPanel();
  inspector.refresh();
}

function handleComposerAction() {
  const rec = store.getView(currentViewKey);
  if (rec?.activeRun) stopCurrentRun(currentViewKey);
  else void sendMessage();
}

// ── Core SSE run execution ────────────────────────────────────
async function sendMessage(forceText, { viewKey = currentViewKey } = {}) {
  if (!auth?.token) {
    showAuthOverlay('请先登录后再发送消息。');
    return;
  }
  const raw = forceText !== undefined ? String(forceText) : inputEl.value;
  const text = raw.trim();
  if (!text) return;
  const vd = getViewDom(viewKey);
  if (text.length > MAX_MESSAGE_LENGTH) {
    appendSystemMessage(vd.thread, `消息长度不能超过 ${MAX_MESSAGE_LENGTH} 个字符。`);
    return;
  }

  const result = store.submitOrQueue(viewKey, text);
  if (result.type === 'queue_full') {
    appendSystemMessage(vd.thread, `当前会话待发送队列已满（上限 ${result.limit} 条），请先等待或清空队列。`);
    return;
  }
  if (result.type === 'queued') {
    if (viewKey === currentViewKey) clearComposerInput();
    if (viewKey === currentViewKey) renderPendingPanel();
    inputEl.focus();
    return;
  }
  if (result.type !== 'start') return;

  store.resumeQueue(viewKey);
  if (viewKey === currentViewKey) {
    clearComposerInput();
    renderPendingPanel();
    updateComposerState();
  }
  await runWithDrain(viewKey, result.run);
}

async function runWithDrain(viewKey, firstRun) {
  // Single pump loop per view guarantees FIFO draining and no concurrent consumers.
  if (pumpRunningViews.has(viewKey)) return;
  pumpRunningViews.add(viewKey);
  try {
    let nextRun = firstRun;
    while (nextRun) {
      await executeRun(viewKey, nextRun);
      const claimed = store.claimNextQueued(viewKey);
      nextRun = claimed ? claimed.run : null;
    }
  } finally {
    pumpRunningViews.delete(viewKey);
    if (viewKey === currentViewKey) renderPendingPanel();
    updateComposerState();
  }
}

async function executeRun(viewKey, run) {
  const vd = getViewDom(viewKey);
  hideWelcome(vd);
  appendUserMessage(vd.thread, run.text);
  vd.transcript.push({ role: 'user', content: run.text, timestamp: new Date().toISOString() });
  if (viewKey === currentViewKey) scrollBottom(true);

  const ui = createRunBubble(vd.thread, {
    getT: () => i18n.t,
    onRetry: () => { void sendMessage(run.text, { viewKey }); },
  });
  if (viewKey === currentViewKey) scrollBottom(true);
  updateComposerState();

  const controller = new AbortController();
  liveControllers.add(controller);
  store.attachController(viewKey, run.runId, controller);

  let idleTimerId = null;
  const totalTimerId = setTimeout(() => {
    store.markTimeout(viewKey, run.runId, 'total');
    controller.abort();
  }, REQUEST_TIMEOUT_MS);
  const armIdleTimer = () => {
    if (idleTimerId !== null) clearTimeout(idleTimerId);
    idleTimerId = setTimeout(() => {
      store.markTimeout(viewKey, run.runId, 'idle');
      controller.abort();
    }, STREAM_IDLE_TIMEOUT_MS);
  };
  const clearTimers = () => {
    clearTimeout(totalTimerId);
    if (idleTimerId !== null) clearTimeout(idleTimerId);
  };

  let lastBoundSid = store.getView(viewKey)?.sessionId || null;
  const handleSessionId = (sid) => {
    if (!sid) return;
    const isNew = store.getView(viewKey)?.sessionId !== sid;
    store.bindSessionId(viewKey, sid);
    run.sessionId = sid;
    lastBoundSid = sid;
    if (viewKey === currentViewKey) {
      localStorage.setItem(SID_KEY, sid);
      updateSubheader();
    }
    if (isNew) {
      if (auth?.token) void fetchSessions();
      else renderSessionList();
      if (viewKey === currentViewKey) renderPendingPanel();
    }
  };

  const handleEvent = (ev) => {
    if (ev.session_id) handleSessionId(ev.session_id);

    if (ev.error) {
      const friendly = friendlySseError(ev.error);
      ui.trace.add('error', '请求失败', friendly);
      if (!ui.hasAnswerText()) ui.applyNonStream(`⚠️ ${friendly}`);
      else ui.addNotice(friendly, 'error');
      return;
    }

    if (ev.progress) {
      const progress = String(ev.progress);
      if (progress === 'tool:done') {
        ui.trace.toolDone(ev.tool_result || {});
      } else if (progress.startsWith('tool:')) {
        const call = ev.tool_call || {};
        ui.trace.toolStart(call.name || progress.slice(5), call.arguments);
      } else if (progress === 'context:compacted') {
        const context = ev.context || {};
        const isSummary = context.mode === 'summary';
        const detail = isSummary
          ? `已对 ${context.dropped_messages || 0} 条较早消息生成摘要，保留最近任务与工具结果`
          : `预算超阈值，已裁剪 ${context.dropped_messages || 0} 条较早消息作为兜底`;
        ui.trace.add('thinking', isSummary ? '上下文已自动摘要压缩' : '上下文超预算执行裁剪兜底', detail);
      } else if (progress !== 'thinking') {
        ui.trace.add('thinking', progress);
      }
      if (viewKey === currentViewKey) scrollBottom();
      return;
    }

    if (ev.final) {
      const text = ui.applyFinal(ev.content);
      if (text !== null && viewKey === currentViewKey) scrollBottom();
      return;
    }

    if (ev.token) {
      ui.appendToken(ev.token);
      ui.scheduleRender(stickToBottom, (stick) => {
        if (viewKey === currentViewKey && stick) scrollBottom(true);
      });
    } else if (ev.done && ev.content && !ui.hasAnswerText()) {
      ui.applyNonStream(ev.content);
    }
  };

  try {
    const sessionId = store.getView(viewKey)?.sessionId || null;
    const chatBody = { message: run.text, stream: true };
    if (sessionId) chatBody.session_id = sessionId;

    const resp = await api.apiFetch('/api/chat', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        // Uses backend's built-in Idempotency-Key lease to prevent duplicate tool execution on retries.
        'Idempotency-Key': run.messageId,
      },
      body: JSON.stringify(chatBody),
      signal: controller.signal,
    });

    if (!resp.ok) {
      const errText = await resp.text().catch(() => '');
      ui.finalize({
        label: '请求失败', cls: 'tag bad',
        notice: `HTTP ${resp.status}${errText ? ` · ${errText.slice(0, 260)}` : ''}`,
        noticeKind: 'error', t: i18n.t,
      });
      pushAssistantTranscript(vd, ui);
      return;
    }

    const contentType = resp.headers.get('content-type') || '';
    if (contentType.includes('text/event-stream')) {
      const reader = resp.body.getReader();
      const decoder = new TextDecoder();
      const parser = createSseParser();
      let reachedDoneMarker = false;
      try {
        while (!parser.ended) {
          armIdleTimer();
          const { done, value } = await reader.read();
          if (idleTimerId !== null) { clearTimeout(idleTimerId); idleTimerId = null; }
          if (done) {
            for (const ev of parser.end()) {
              if (ev.__doneMarker) { reachedDoneMarker = true; break; }
              handleEvent(ev);
            }
            break;
          }
          for (const ev of parser.push(decoder.decode(value, { stream: true }))) {
            if (ev.__doneMarker) { reachedDoneMarker = true; break; }
            handleEvent(ev);
          }
          if (reachedDoneMarker || parser.ended) break;
        }
      } finally {
        // [DONE] is authoritative: cancel reader immediately to release HTTP/conn resources
        // without waiting for backend persistence TCP EOF.
        try { await reader.cancel(); } catch { /* already closed */ }
      }
    } else {
      const data = await resp.json();
      if (data.session_id) handleSessionId(data.session_id);
      ui.applyNonStream(data.reply || data.content || '');
    }

    const hadFatalError = ui.bubble.querySelector('.stopped-note.err');
    ui.finalize({
      label: hadFatalError ? '出错结束' : '已完成',
      cls: hadFatalError ? 'tag bad' : 'tag ok',
      t: i18n.t,
    });
    pushAssistantTranscript(vd, ui);
  } catch (e) {
    const outcome = resolveAbortOutcome({
      errorName: e.name,
      stopReason: run.stopReason,
      timeoutKind: run.timeoutKind,
    });
    if (outcome === 'user_stopped') {
      ui.finalize({ label: '已中止', cls: 'tag warn', notice: i18n.t.stopped, noticeKind: 'warn', t: i18n.t });
    } else if (outcome === 'idle_timeout' || outcome === 'total_timeout') {
      const msg = outcome === 'idle_timeout' ? i18n.t.idleTimeout : i18n.t.totalTimeout;
      ui.finalize({ label: '超时中断', cls: 'tag bad', notice: msg, noticeKind: 'error', t: i18n.t });
    } else {
      ui.finalize({
        label: '连接中断', cls: 'tag bad',
        notice: `${i18n.t.connFail}: ${e.message || '网络异常'}`, noticeKind: 'error', t: i18n.t,
      });
    }
    pushAssistantTranscript(vd, ui);
  } finally {
    clearTimers();
    liveControllers.delete(controller);
    store.finishRun(viewKey, run.runId);
    if (viewKey === currentViewKey) {
      updateComposerState();
      renderPendingPanel();
      if (stickToBottom) scrollBottom(true);
    }
    inspector.refresh();
    if (auth?.token) void fetchSessions().then(() => updateSubheader());
    void lastBoundSid;
  }
}

// ── Composer events ───────────────────────────────────────────
function clearComposerInput() {
  inputEl.value = '';
  $('char-count').textContent = '0/4000';
  autoResizeInput();
}

function autoResizeInput() {
  inputEl.style.height = 'auto';
  inputEl.style.height = `${Math.min(inputEl.scrollHeight, 180)}px`;
}

inputEl.addEventListener('input', () => {
  if (inputEl.value.length > MAX_MESSAGE_LENGTH) inputEl.value = inputEl.value.slice(0, MAX_MESSAGE_LENGTH);
  $('char-count').textContent = `${inputEl.value.length}/4000`;
  autoResizeInput();
});

inputEl.addEventListener('keydown', (e) => {
  // e.isComposing / keyCode 229 guard prevents Chinese IME candidate confirmation from firing send.
  if (e.key === 'Enter' && !e.shiftKey) {
    if (e.isComposing || e.keyCode === 229) return;
    e.preventDefault();
    void sendMessage();
  }
});

sendBtn.addEventListener('click', handleComposerAction);

function renderQuickPrompts() {
  const wrap = $('quickPrompts');
  clearEl(wrap);
  wrap.appendChild(h('span', { class: 'muted', style: 'font-size:12px;align-self:center', text: i18n.t.quickLabel }));
  for (const q of i18n.t.quick) {
    wrap.appendChild(h('button', {
      type: 'button', class: 'btn btn-sm',
      dataset: { quickPrompt: q.prompt },
      text: q.label,
    }));
  }
}

$('quickPrompts').addEventListener('click', (e) => {
  const btn = e.target.closest('button[data-quick-prompt]');
  if (!btn) return;
  void sendMessage(btn.dataset.quickPrompt);
});

// Delegated click handlers on thread (welcome feature cards) and pending panel.
scroller.addEventListener('click', (e) => {
  const card = e.target.closest('[data-feature-prompt]');
  if (!card) return;
  inputEl.value = card.dataset.featurePrompt || '';
  $('char-count').textContent = `${inputEl.value.length}/4000`;
  autoResizeInput();
  inputEl.focus();
});

$('pendingPanel').addEventListener('click', (e) => {
  const row = e.target.closest('.pending-item');
  const queueBtn = e.target.closest('button[data-queue-action]');
  if (queueBtn) {
    const action = queueBtn.dataset.queueAction;
    if (action === 'clear') {
      store.clearPending(currentViewKey);
      renderPendingPanel();
    } else if (action === 'resume') {
      store.resumeQueue(currentViewKey);
      renderPendingPanel();
      const claimed = store.claimNextQueued(currentViewKey);
      if (claimed) void runWithDrain(currentViewKey, claimed.run);
    }
    return;
  }
  if (!row) return;
  const itemId = row.dataset.itemId;
  if (e.target.closest('button[data-remove-pending]')) {
    store.removePending(currentViewKey, itemId);
    renderPendingPanel();
    return;
  }
  const steerBtn = e.target.closest('button[data-steer]');
  if (steerBtn) void steerQueuedItem(currentViewKey, itemId, steerBtn.dataset.steer);
});

// ── Auth / login / logout ─────────────────────────────────────
async function doLogin() {
  const username = $('authUsername').value.trim();
  const password = $('authPassword').value;
  const errEl = $('authError');
  const btn = $('authSubmit');
  errEl.textContent = '';
  if (!username) { errEl.textContent = '请输入用户名'; return; }
  btn.disabled = true;
  const prev = btn.textContent;
  btn.textContent = '登录中…';
  try {
    const body = password ? { username, password } : { username };
    const resp = await fetch('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (!resp.ok) {
      errEl.textContent = resp.status === 401 ? '密码错误，或用户名与已有账号不匹配' : `登录失败（HTTP ${resp.status}）`;
      return;
    }
    const data = await resp.json();
    if (!data.token) {
      errEl.textContent = '服务端未返回登录令牌（token），请检查 JWT 认证配置。';
      return;
    }
    saveAuth({ user_id: data.user_id, username: data.username || username, token: data.token });
    $('authPassword').value = '';
    abortAllLiveStreams();
    resetViewDoms();
    sessionsCache = [];
    hideAuthOverlay();
    renderUserBadge();
    await bootstrapSessions();
    inputEl.focus();
  } catch (e) {
    errEl.textContent = `连接失败：${e.message}`;
  } finally {
    btn.disabled = false;
    btn.textContent = prev;
  }
}

function doLogout() {
  abortVoiceInput();
  clearAuth();
  abortAllLiveStreams();
  sessionsCache = [];
  resetViewDoms();
  setSidebarOpen(false);
  renderUserBadge();
  renderSessionList();
  showAuthOverlay('');
}

$('authForm').addEventListener('submit', (e) => { e.preventDefault(); void doLogin(); });
$('logoutBtn').addEventListener('click', doLogout);

// ── Header actions & sidebar ──────────────────────────────────
$('menuBtn').addEventListener('click', () => setSidebarOpen(!sidebarOpen));
$('sidebarBackdrop').addEventListener('click', () => setSidebarOpen(false));
document.querySelector('[data-action="close-sidebar"]').addEventListener('click', () => setSidebarOpen(false));
$('newChatBtn').addEventListener('click', () => newChat());
$('clearBtn').addEventListener('click', clearCurrentChat);
$('sessionList').addEventListener('click', (e) => {
  const item = e.target.closest('[data-session-id]');
  if (item) void openSession(item.dataset.sessionId);
});
$('sessionList').addEventListener('keydown', (e) => {
  if (e.key === 'Enter' || e.key === ' ') {
    const item = e.target.closest('[data-session-id]');
    if (item) { e.preventDefault(); void openSession(item.dataset.sessionId); }
  }
});

$('exportBtn').addEventListener('click', () => {
  const vd = getViewDom(currentViewKey);
  const rec = store.getView(currentViewKey);
  const payload = {
    agent: 'SimpleAgent v2.1',
    exported_at: new Date().toISOString(),
    session_id: rec?.sessionId || null,
    language: i18n.lang,
    messages: vd.transcript,
  };
  downloadJson(`simple-agent-session-${Date.now()}.json`, payload);
  appendSystemMessage(vd.thread, `已导出当前会话 JSON（共 ${vd.transcript.length} 条正式对话，不含临时思考轨迹）。`);
});

async function fetchHealthDetail() {
  try {
    const data = await api.jget('/api/health');
    const memPct = data.system ? `${data.system.memory_percent}%` : '?';
    const cpuPct = data.system ? `${data.system.cpu_percent}%` : '?';
    const llmText = data.llm?.reachable ? '在线' : '离线';
    const uptime = data.uptime_seconds ? `${Math.floor(data.uptime_seconds / 60)} 分钟` : '?';
    appendSystemMessage(getViewDom(currentViewKey).thread,
      `${data.agent || 'SimpleAgent'} v${data.version} · CPU ${cpuPct} · 内存 ${memPct} · LLM ${llmText} · 已运行 ${uptime}`);
    updateHealthBadge(data);
  } catch (e) {
    appendSystemMessage(getViewDom(currentViewKey).thread, `健康检查失败：${e.message}`);
  }
}

function updateHealthBadge(d) {
  const ok = d?.ok !== false;
  $('healthDot').className = `dot ${ok ? 'ok' : 'warn'}`;
  $('status-text').textContent = ok ? `v${d.version || ''}` : '降级运行';
}

function pollHealth() {
  api.apiFetch('/api/health', { cache: 'no-store' })
    .then((r) => r.json())
    .then(updateHealthBadge)
    .catch(() => {
      $('healthDot').className = 'dot bad';
      $('status-text').textContent = '离线';
    });
}

$('healthBtn').addEventListener('click', () => void fetchHealthDetail());

// ── i18n ──────────────────────────────────────────────────────
function applyLang() {
  const t = i18n.t;
  localStorage.setItem(LANG_KEY, i18n.lang);
  inputEl.placeholder = t.placeholder;
  $('langBtn').textContent = t.langBtn;
  $('sidebarTitle').textContent = t.sidebarTitle;
  $('newChatLabel').textContent = t.newChat;
  renderQuickPrompts();
  for (const vd of viewDoms.values()) vd.welcomeEl?._applyLang?.(t);
  updateComposerState();
}

$('langBtn').addEventListener('click', () => {
  i18n.toggle();
  applyLang();
});

// ── Voice input (Web Audio PCM capture -> backend SiliconFlow ASR) ──
// Chrome's Web Speech API requires Google servers (unreachable here).  Capture
// 16 kHz mono PCM16 locally and upload to /api/voice/transcribe on stop.
let voiceCapture = null;
let recording = false;
let voiceBaseText = '';
let voiceUploadToken = 0;
let maxRecordTimer = null;
let voiceErrorAutoClearTimer = null;

function clearVoiceTimers() {
  if (maxRecordTimer) { clearTimeout(maxRecordTimer); maxRecordTimer = null; }
}

function releaseVoiceCapture(cap) {
  if (!cap) return;
  try { if (cap.processor) { cap.processor.onaudioprocess = null; cap.processor.disconnect(); } } catch { /* ignore */ }
  try { if (cap.source) cap.source.disconnect(); } catch { /* ignore */ }
  try { if (cap.stream) cap.stream.getTracks().forEach((t) => t.stop()); } catch { /* ignore */ }
  try { if (cap.context && cap.context.state !== 'closed') void cap.context.close(); } catch { /* ignore */ }
}

function setVoiceUI(state, message = '') {
  const btn = $('voiceBtn');
  const bar = $('voiceBar');
  const barText = $('voiceBarText');
  if (voiceErrorAutoClearTimer) { clearTimeout(voiceErrorAutoClearTimer); voiceErrorAutoClearTimer = null; }

  btn.classList.toggle('recording', state === 'recording');
  btn.classList.toggle('processing', state === 'processing');
  btn.setAttribute('aria-pressed', state === 'recording' ? 'true' : 'false');

  if (state === 'recording') {
    btn.replaceChildren(svgIcon('stopSquare', 17));
    btn.title = i18n.lang === 'cn' ? '点击停止语音输入' : 'Stop voice input';
    btn.setAttribute('aria-label', btn.title);
    bar.classList.remove('hidden', 'error', 'processing');
    barText.textContent = message || (i18n.lang === 'cn'
      ? '正在录音…说完点击红色按钮结束，识别结果会自动填入输入框'
      : 'Recording… click the red button to finish');
  } else if (state === 'processing') {
    btn.replaceChildren(svgIcon('mic', 17));
    btn.title = i18n.lang === 'cn' ? '正在识别语音…' : 'Transcribing…';
    bar.classList.remove('hidden', 'error');
    bar.classList.add('processing');
    barText.textContent = message || (i18n.lang === 'cn' ? '正在识别语音，请稍候…' : 'Transcribing audio…');
  } else if (state === 'error') {
    btn.replaceChildren(svgIcon('mic', 17));
    btn.title = i18n.lang === 'cn' ? '语音输入（出错，点击重试）' : 'Voice input (retry)';
    btn.setAttribute('aria-label', btn.title);
    bar.classList.remove('hidden', 'processing');
    bar.classList.add('error');
    barText.textContent = message;
    voiceErrorAutoClearTimer = setTimeout(() => {
      bar.classList.add('hidden');
      bar.classList.remove('error');
    }, 9000);
  } else {
    btn.replaceChildren(svgIcon('mic', 17));
    btn.title = i18n.lang === 'cn' ? '语音输入（后端语音识别）' : 'Voice input (server ASR)';
    btn.setAttribute('aria-label', btn.title);
    bar.classList.add('hidden');
    bar.classList.remove('error', 'processing');
  }
}

function friendlyMicError(err) {
  const cn = i18n.lang === 'cn';
  const name = err?.name || String(err || '');
  if (name === 'NotAllowedError' || name === 'PermissionDeniedError' || name === 'SecurityError') {
    return cn ? '麦克风权限被拒绝：请点击地址栏左侧的锁形图标，允许麦克风权限后重试' : 'Microphone permission denied. Allow microphone access in the address bar and retry.';
  }
  return cn ? '未检测到可用麦克风或设备被占用，请检查麦克风后重试' : 'No microphone available or device busy. Check your audio input.';
}

function abortVoiceInput() {
  clearVoiceTimers();
  voiceUploadToken += 1;
  const cap = voiceCapture;
  voiceCapture = null;
  recording = false;
  releaseVoiceCapture(cap);
  setVoiceUI('idle');
}

async function toggleVoiceInput() {
  if (recording) {
    const cap = voiceCapture;
    voiceCapture = null;
    recording = false;
    clearVoiceTimers();
    releaseVoiceCapture(cap);

    const pcm = cap ? concatInt16Arrays(cap.chunks) : new Int16Array(0);
    // Require >= 0.2s of audio at 16 kHz (3200 samples)
    if (pcm.length < 3200) {
      setVoiceUI('error', i18n.lang === 'cn' ? '录音时间太短，请说话后再点击结束（至少 0.2 秒）' : 'Recording too short. Speak for at least 0.2 seconds.');
      return;
    }

    const token = ++voiceUploadToken;
    setVoiceUI('processing');
    try {
      const timeoutSignal = AbortSignal.timeout ? AbortSignal.timeout(65000) : undefined;
      const resp = await api.apiFetch(`/api/voice/transcribe?sample_rate=16000`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/octet-stream' },
        body: pcm.buffer,
        ...(timeoutSignal ? { signal: timeoutSignal } : {}),
      });
      const data = await resp.json().catch(() => ({}));
      if (token !== voiceUploadToken) return;
      if (!resp.ok) {
        throw new Error(data.detail || data.error || `HTTP ${resp.status}`);
      }
      const transcript = String(data.text || '').trim();
      if (!transcript) {
        setVoiceUI('error', i18n.lang === 'cn' ? '没有识别到清晰语音，请靠近麦克风再试一次' : 'No clear speech recognized. Move closer and retry.');
        inputEl.focus();
        return;
      }
      inputEl.value = mergeTranscript(inputEl.value || voiceBaseText, transcript, MAX_MESSAGE_LENGTH);
      $('char-count').textContent = `${inputEl.value.length}/4000`;
      inputEl.dispatchEvent(new Event('input', { bubbles: true }));
      setVoiceUI('idle');
      inputEl.focus();
    } catch (err) {
      if (token !== voiceUploadToken) return;
      const detail = err?.name === 'TimeoutError'
        ? (i18n.lang === 'cn' ? '语音识别超时，请缩短单次语音时长后重试' : 'Speech recognition timed out; try a shorter clip.')
        : String(err?.message || err || 'unknown');
      setVoiceUI('error', i18n.lang === 'cn' ? `语音识别失败：${detail}` : `Speech recognition failed: ${detail}`);
    }
    return;
  }

  abortVoiceInput();
  if (!navigator.mediaDevices?.getUserMedia || !(window.AudioContext || window.webkitAudioContext)) {
    setVoiceUI('error', i18n.lang === 'cn' ? '当前浏览器不支持麦克风采集，请使用 Chrome / Edge 并确认通过 localhost 访问' : 'Microphone capture is not supported in this browser context.');
    return;
  }

  const token = ++voiceUploadToken;
  voiceBaseText = inputEl.value;
  setVoiceUI('recording', i18n.lang === 'cn' ? '正在请求麦克风权限…' : 'Requesting microphone permission…');

  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      video: false,
    });
  } catch (err) {
    if (token !== voiceUploadToken) return;
    setVoiceUI('error', friendlyMicError(err));
    return;
  }
  if (token !== voiceUploadToken) {
    stream.getTracks().forEach((t) => t.stop());
    return;
  }

  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    const context = new AudioCtx();
    if (context.state === 'suspended') await context.resume().catch(() => {});
    const source = context.createMediaStreamSource(stream);
    const processor = context.createScriptProcessor(4096, 1, 1);
    const cap = { stream, context, source, processor, chunks: [] };
    voiceCapture = cap;
    processor.onaudioprocess = (ev) => {
      if (voiceCapture !== cap || !recording) return;
      const data = ev.inputBuffer.getChannelData(0);
      cap.chunks.push(resampleToPcm16(new Float32Array(data), context.sampleRate, 16000));
    };
    source.connect(processor);
    processor.connect(context.destination);
    recording = true;
    setVoiceUI('recording');
    maxRecordTimer = setTimeout(() => {
      if (voiceCapture === cap && recording) void toggleVoiceInput();
    }, 60000);
  } catch (err) {
    releaseVoiceCapture({ stream });
    voiceCapture = null;
    recording = false;
    if (token === voiceUploadToken) {
      setVoiceUI('error', i18n.lang === 'cn' ? '无法启动录音，请确认麦克风未被其他应用独占' : 'Could not start recording. Check microphone usage.');
    }
  }
}

$('voiceBtn').addEventListener('click', toggleVoiceInput);

document.addEventListener('keydown', (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault();
    newChat();
  } else if (e.key === 'Escape') {
    if (window.innerWidth <= 860 && sidebarOpen) setSidebarOpen(false);
    inspector.close();
  }
});

window.addEventListener('resize', () => {
  if (window.innerWidth > 860) $('sidebarBackdrop').classList.remove('show');
  else if (sidebarOpen) $('sidebarBackdrop').classList.add('show');
});

// ── Init ──────────────────────────────────────────────────────
const inspector = createInspector({
  api,
  getSessionId: () => store.getView(currentViewKey)?.sessionId || null,
  onToast: (msg) => appendSystemMessage(getViewDom(currentViewKey).thread, msg),
});

function initChromeIcons() {
  $('menuBtn').replaceChildren(svgIcon('menu', 18));
  $('voiceBtn').replaceChildren(svgIcon('mic', 17));
}

(async function init() {
  initSharedChrome();
  initChromeIcons();
  setSidebarOpen(sidebarOpen);
  applyLang();
  applyTheme(localStorage.getItem('theme') === 'light' ? 'light' : 'dark');
  pollHealth();
  setInterval(() => { if (!document.hidden && auth?.token) pollHealth(); }, 15000);

  loadAuth();
  if (auth?.token) {
    hideAuthOverlay();
    renderUserBadge();
    await bootstrapSessions();
    inputEl.focus();
  } else {
    renderUserBadge();
    newChat(true);
    showAuthOverlay('');
  }
})();
