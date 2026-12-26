// Message bubbles, per-turn formal answer segments and run-trace timeline.
import { h, clockNow, svgIcon } from '../lib/dom.js';
import { renderMarkdown } from '../lib/markdown.js';

export function friendlySseError(rawDetail) {
  const detail = String(rawDetail || '');
  if (/system message must be at the beginning/i.test(detail)) {
    return '本地模型拒绝了对话消息格式：system 消息必须位于第一条。系统已自动整理消息，请重试；若仍失败请新建会话。';
  }
  if (/no user query found in messages/i.test(detail)) {
    return '本地模型拒绝了对话消息格式：请求中没有 user 消息。系统已自动保留当前问题，请重试；若仍失败请新建会话。';
  }
  if (/jinja exception|chat template/i.test(detail)) {
    return '本地模型的 chat template 无法处理当前消息格式，请重试；详细原因已记录在服务端日志。';
  }
  if (/budget|预算/i.test(detail) && /exceed|超/i.test(detail)) {
    return `触发预算限制，本轮已被网关拦截：${detail}`;
  }
  return detail || 'LLM 调用失败，请检查模型服务状态和配置。';
}

export function compactTraceDetail(value, limit = 240) {
  if (value == null || value === '') return '';
  let text;
  if (typeof value === 'string') text = value;
  else { try { text = JSON.stringify(value); } catch { text = String(value); } }
  return text.length > limit ? `${text.slice(0, limit)}…` : text;
}

export function createWelcomeBlock(t) {
  const root = h('div', { class: 'welcome' });
  const iconBox = h('div', { style: 'color:var(--accent);display:flex;justify-content:center' }, svgIcon('shield', 36));
  const title = h('h2', { text: t.welcomeTitle });
  const desc = h('p', { text: t.welcomeDesc });
  const grid = h('div', { class: 'welcome-features' });
  const cards = t.features.map((f) => {
    const card = h('button', {
      type: 'button',
      class: 'welcome-feature',
      dataset: { featurePrompt: f.prompt },
    },
      h('span', { class: 'wf-icon' }, svgIcon(f.icon || 'chat', 18)),
      h('span', { class: 'wf-title', text: f.title }),
      h('span', { class: 'wf-desc', text: f.desc }));
    grid.appendChild(card);
    return card;
  });
  root.append(iconBox, title, desc, grid);
  root._applyLang = (nextT) => {
    title.textContent = nextT.welcomeTitle;
    desc.textContent = nextT.welcomeDesc;
    nextT.features.forEach((f, i) => {
      const c = cards[i];
      if (!c) return;
      c.dataset.featurePrompt = f.prompt;
      c.querySelector('.wf-title').textContent = f.title;
      c.querySelector('.wf-desc').textContent = f.desc;
    });
  };
  return root;
}

export function appendUserMessage(container, text, { timeText = clockNow(), interjectLabel = '' } = {}) {
  const row = h('div', { class: 'msg-row user' });
  const bubble = h('div', { class: 'msg user', text });
  if (interjectLabel) {
    bubble.appendChild(h('div', { class: 'interject-badge', text: interjectLabel, style: 'margin-left:0;margin-top:5px;display:inline-block;background:rgba(255,255,255,0.2);color:#fff' }));
  }
  row.appendChild(bubble);
  if (timeText) row.appendChild(h('div', { class: 'msg-time', text: timeText }));
  container.appendChild(row);
  return row;
}

export function appendStaticAssistantMessage(container, text, { timeText = '', t }) {
  const row = h('div', { class: 'msg-row assistant' });
  const bubble = h('div', { class: 'msg assistant' });
  bubble.appendChild(h('div', { class: 'md-body', html: renderMarkdown(text) }));
  row.appendChild(bubble);
  row.appendChild(h('div', { class: 'msg-time', text: timeText }));
  addMessageActions(row, bubble, () => text, t);
  container.appendChild(row);
  return row;
}

export function appendSystemMessage(container, text) {
  const row = h('div', { class: 'msg-row system' });
  row.appendChild(h('div', { class: 'msg system', text }));
  container.appendChild(row);
  return row;
}

function addMessageActions(row, bubble, getText, t, retryHandler = null) {
  const actions = h('div', { class: 'msg-actions' });
  const copyBtn = h('button', {
    type: 'button', class: 'msg-action-btn', text: t.copy,
    onclick: async () => {
      const text = getText();
      if (!text) return;
      try {
        await navigator.clipboard.writeText(text);
        copyBtn.textContent = t.copied;
        setTimeout(() => { copyBtn.textContent = t.copy; }, 1400);
      } catch { copyBtn.textContent = '复制失败'; }
    },
  });
  actions.appendChild(copyBtn);
  const speakBtn = h('button', {
    type: 'button', class: 'msg-action-btn', text: t.speak,
    onclick: () => speakText(getText(), localStorage.getItem('lang') === 'en' ? 'en-US' : 'zh-CN'),
  });
  actions.appendChild(speakBtn);
  if (retryHandler) {
    actions.appendChild(h('button', {
      type: 'button', class: 'msg-action-btn', text: t.retry, onclick: retryHandler,
    }));
  }
  row.appendChild(actions);
}

export function speakText(text, langTag = 'zh-CN') {
  if (!window.speechSynthesis) return;
  window.speechSynthesis.cancel();
  const clean = String(text || '').replace(/[*#[\]_`~]/g, '').slice(0, 500);
  if (!clean.trim()) return;
  const utter = new SpeechSynthesisUtterance(clean);
  utter.lang = langTag;
  utter.rate = 1;
  window.speechSynthesis.speak(utter);
}

/** Create live run bubble: answer segments on top, collapsible trace drawer below. */
export function createRunBubble(container, { getT, onRetry }) {
  const row = h('div', { class: 'msg-row assistant' });
  const bubble = h('div', { class: 'msg assistant' });
  const answerBox = h('div', { class: 'run-answer-segments' });
  bubble.appendChild(answerBox);
  row.appendChild(bubble);
  container.appendChild(row);

  // Trace drawer
  const traceRoot = h('div', { class: 'run-trace collapsed' });
  const chevron = h('span', { class: 'run-trace-chevron', text: '▶' });
  const summary = h('span', { text: '思考过程 · 工具调用 0 次' });
  const statusTag = h('span', { class: 'tag accent', style: 'margin-left:auto', text: '运行中' });
  const toggle = h('button', { type: 'button', class: 'run-trace-toggle', onclick: () => traceRoot.classList.toggle('collapsed') }, chevron, summary, statusTag);
  const traceBody = h('div', { class: 'run-trace-body' });
  traceRoot.append(toggle, traceBody);
  bubble.appendChild(traceRoot);

  const trace = {
    steps: 0,
    tools: 0,
    openToolStep: null,
    lastKey: '',
    updateSummary() {
      summary.textContent = `思考过程 · 工具调用 ${trace.tools} 次 · ${trace.steps} 个步骤`;
    },
    add(kind, label, detail = '') {
      const dedupeKey = `${kind}|${label}|${detail}`;
      if (kind === 'thinking' && label === '思考中…' && trace.lastKey === dedupeKey) return null;
      trace.lastKey = dedupeKey;
      const detailEl = detail ? h('span', { class: 'trace-step-detail', text: compactTraceDetail(detail) }) : null;
      const step = h('div', { class: `trace-step ${kind}` }, h('span', { class: 'trace-step-label', text: label }), detailEl);
      traceBody.appendChild(step);
      trace.steps += 1;
      trace.updateSummary();
      traceBody.scrollTop = traceBody.scrollHeight;
      return step;
    },
    toolStart(name, args) {
      trace.tools += 1;
      const step = trace.add('tool', `调用工具：${name}`, compactTraceDetail(args));
      trace.openToolStep = step;
      trace.updateSummary();
    },
    toolDone(result = {}) {
      const ok = result.ok !== false;
      if (trace.openToolStep && trace.openToolStep.isConnected) {
        const lbl = trace.openToolStep.querySelector('.trace-step-label');
        if (lbl) {
          lbl.textContent = `${result.name || ''} · ${ok ? '工具完成' : '工具失败（已降级处理）'}`.trim();
          lbl.parentElement.className = `trace-step ${ok ? 'result' : 'error'}`;
        }
        trace.openToolStep = null;
      } else {
        trace.add(ok ? 'result' : 'error', ok ? '工具完成' : '工具失败', result.name || '');
      }
    },
    finish(stateLabel, cls = 'tag') {
      statusTag.textContent = stateLabel;
      statusTag.className = `${cls}`;
      traceRoot.classList.add('collapsed');
      trace.updateSummary();
    },
  };
  trace.add('thinking', '思考中…');

  // Segments: each NEXT_TURN steer emits a separate `final` frame -> separate segment.
  let currentSeg = null;
  let rafId = null;
  let rawText = '';

  function makeSegment() {
    const wrap = h('div', { class: 'run-segment' });
    const md = h('div', { class: 'md-body' });
    wrap.appendChild(md);
    answerBox.appendChild(wrap);
    currentSeg = { wrap, md, text: '', finalized: false, noticeEl: null };
    rawText = '';
    return currentSeg;
  }
  makeSegment();

  const api = {
    row, bubble, trace,
    get fullText() {
      return Array.from(answerBox.querySelectorAll('.md-body')).map((el) => el.textContent).join('\n\n');
    },
    hasAnswerText() {
      return Array.from(answerBox.querySelectorAll('.md-body')).some((el) => el.textContent.trim());
    },
    getSegments() {
      return Array.from(answerBox.querySelectorAll('.md-body')).map((el) => el.textContent.trim()).filter(Boolean);
    },
    renderNow() {
      if (rafId !== null) { cancelAnimationFrame(rafId); rafId = null; }
      currentSeg.md.innerHTML = renderMarkdown(currentSeg.text);
    },
    scheduleRender(nearBottom, scrollFn) {
      if (rafId !== null) return;
      rafId = requestAnimationFrame(() => {
        rafId = null;
        api.renderNow();
        scrollFn(nearBottom);
      });
    },
    appendToken(token) {
      if (currentSeg.finalized) makeSegment();
      currentSeg.text += token;
      rawText = currentSeg.text;
    },
    applyFinal(content) {
      const text = content || currentSeg.text || '';
      if (!currentSeg.finalized) {
        currentSeg.text = text;
        currentSeg.finalized = true;
      } else if (content) {
        const seg = makeSegment();
        seg.text = content;
        seg.finalized = true;
      } else {
        return null;
      }
      api.renderNow();
      return currentSeg.text;
    },
    applyNonStream(text) {
      currentSeg.text = text || '';
      currentSeg.finalized = true;
      api.renderNow();
    },
    addNotice(text, kind = 'warn') {
      const cls = kind === 'error' ? 'stopped-note err' : 'stopped-note';
      const el = h('div', { class: cls, text });
      currentSeg.wrap.appendChild(el);
      currentSeg.noticeEl = el;
    },
    finalize({ label = '已完成', cls = 'tag ok', notice = '', noticeKind = 'warn', showActions = true, t = getT() } = {}) {
      if (rafId !== null) { cancelAnimationFrame(rafId); rafId = null; }
      api.renderNow();
      if (notice) api.addNotice(notice, noticeKind);
      trace.finish(label, cls);
      const combined = Array.from(answerBox.querySelectorAll('.md-body'))
        .map((el) => el.textContent.trim()).filter(Boolean).join('\n\n');
      if (showActions && row.parentNode && !row.querySelector('.msg-actions')) {
        addMessageActions(row, bubble, () => combined, t, onRetry || null);
      }
      if (!combined && !notice) {
        bubble.appendChild(h('div', { class: 'muted', style: 'font-size:12px;padding:0 4px 6px', text: '(空回复)' }));
      }
      row.appendChild(h('div', { class: 'msg-time', text: clockNow() }));
      return combined;
    },
    markFatal(message, { keepPartial = true } = {}) {
      trace.add('error', '请求失败', message);
      if (!keepPartial || !currentSeg.text.trim()) currentSeg.text = '';
      api.renderNow();
    },
  };
  void rawText;
  return api;
}
