// Shared helpers for dashboard & a2a pages.
import { $, svgIcon } from './dom.js';

export function currentTheme() {
  return document.documentElement.getAttribute('data-theme') === 'light' ? 'light' : 'dark';
}

export function applyTheme(theme) {
  const t = theme === 'light' ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', t);
  localStorage.setItem('theme', t);
  const btn = $('themeBtn');
  if (btn) {
    btn.replaceChildren(svgIcon(t === 'light' ? 'moon' : 'sun', 16));
    btn.title = t === 'light' ? '切换为深色主题' : '切换为浅色主题';
  }
}

export function initSharedChrome() {
  applyTheme(currentTheme());
  $('themeBtn')?.addEventListener('click', () => {
    applyTheme(currentTheme() === 'light' ? 'dark' : 'light');
  });
}

export function safeNumber(n, fallback = null) {
  const value = Number(n);
  return Number.isFinite(value) ? value : fallback;
}

export function safeInt(n, fallback = 0) {
  return safeNumber(n, fallback);
}

export function fmtNum(n) {
  return n == null ? '–' : Number(n).toLocaleString();
}

export function fmtMoney(n, currency) {
  if (n == null || !Number.isFinite(Number(n))) return '–';
  const cur = currency || 'USD';
  return `${cur} ${Number(n).toFixed(4)}`;
}

export function statusTagClass(state) {
  const s = String(state || '').toLowerCase();
  if (['completed', 'submitted', 'closed', 'ok'].includes(s)) return 'ok';
  if (['working', 'queued', 'running', 'cancel_requested', 'half_open'].includes(s)) return 'warn';
  if (['failed', 'timed_out', 'cancelled', 'open', 'error'].includes(s)) return 'bad';
  return '';
}

export function stateLabelCn(state) {
  const map = {
    closed: '正常', open: '已熔断', half_open: '恢复探测中',
    completed: '已完成', working: '执行中', submitted: '已提交',
    failed: '失败', timed_out: '超时', cancelled: '已取消', cancel_requested: '取消中', queued: '排队中',
  };
  return map[state] || state || '未知';
}

/** Extract human content from engine result or Python-dict-like legacy strings. */
export function resultText(task) {
  const content = task && task.message && task.message.content;
  if (content == null) return '';
  if (typeof content !== 'string') return JSON.stringify(content);
  const match = content.match(/(?:^|[,{]\s*)['"]content['"]\s*:\s*(['"])([\s\S]*?)\1(?:\s*,|\s*})/);
  return (match ? match[2] : content).replace(/\\n/g, '\n');
}

export function a2aCounts(st) {
  const c = st?.counters || {};
  const p = (st?.local && st.local.persisted) || {};
  const persistedTotal = Object.values(p).reduce((sum, v) => sum + safeInt(v, 0), 0);
  const count = (key) => Math.max(safeInt(c[key], 0), safeInt(p[key], 0));
  return {
    submitted: Math.max(safeInt(c.submitted, 0), persistedTotal),
    completed: count('completed'),
    failed: count('failed'),
    timed_out: count('timed_out'),
    cancelled: count('cancelled'),
    conflicts: safeInt(c.conflicts, 0),
  };
}
