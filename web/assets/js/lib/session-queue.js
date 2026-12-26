// Per-view Agent run & message queue state machine.
// Pure JS module with zero DOM/fetch dependencies -> tested via `node --test`.
//
// Key invariants:
// 1. Every conversation view owns ONE persistent record (keyed by immutable viewKey).
//    Assigning a backend session_id updates record.sessionId in place instead of
//    re-keying the record, so queued messages never get stranded under a draft key.
// 2. pending queues are strictly per view: cross-view rendering/steering is impossible
//    because lookups only search that view's own pending array.
// 3. A run records stopReason ON the run object. AbortController.abort() surfaces the
//    real stop reason ('user' vs 'timeout'/'idle'), never a stale local default.
// 4. User stop pauses automatic queue draining so pressing Stop actually stops work.

export function createIdFactory(prefix = 'run') {
  let seq = 0;
  return () => {
    seq += 1;
    if (globalThis.crypto?.randomUUID) return `${prefix}-${globalThis.crypto.randomUUID()}`;
    return `${prefix}-${Date.now()}-${seq}-${Math.random().toString(16).slice(2)}`;
  };
}

export function resolveAbortOutcome({ errorName, stopReason, timeoutKind }) {
  if (stopReason === 'user') return 'user_stopped';
  if (timeoutKind === 'idle') return 'idle_timeout';
  if (timeoutKind === 'total') return 'total_timeout';
  if (errorName === 'AbortError') return 'user_stopped';
  return 'error';
}

export function createRunQueueStore({ makeId = createIdFactory(), now = () => Date.now() } = {}) {
  const views = new Map(); // viewKey -> record
  const MAX_PENDING_PER_VIEW = 50;

  function ensureView(viewKey) {
    if (!viewKey) throw new Error('viewKey is required');
    let rec = views.get(viewKey);
    if (!rec) {
      rec = {
        viewKey,
        sessionId: null,
        activeRun: null,
        isPumping: false,
        queuePaused: false,
        pending: [],
      };
      views.set(viewKey, rec);
    }
    return rec;
  }

  function getView(viewKey) {
    return views.get(viewKey) || null;
  }

  function findViewBySession(sessionId) {
    if (!sessionId) return null;
    for (const rec of views.values()) {
      if (rec.sessionId === sessionId) return rec;
    }
    return null;
  }

  function findOrCreateSessionView(sessionId) {
    const existing = findViewBySession(sessionId);
    if (existing) return existing;
    const rec = ensureView(sessionId);
    rec.sessionId = sessionId;
    return rec;
  }

  function bindSessionId(viewKey, sessionId) {
    const rec = ensureView(viewKey);
    if (!sessionId) return rec;
    rec.sessionId = sessionId;
    if (rec.activeRun) rec.activeRun.sessionId = sessionId;
    return rec;
  }

  /** Returns { type: 'start', run } or { type: 'queued', item }. */
  function submitOrQueue(viewKey, text, { sessionId = null, messageId = makeId('msg') } = {}) {
    const clean = String(text || '').trim();
    if (!clean) return { type: 'ignored' };
    const rec = ensureView(viewKey);
    if (sessionId && !rec.sessionId) rec.sessionId = sessionId;
    if (rec.activeRun) {
      if (rec.pending.length >= MAX_PENDING_PER_VIEW) {
        return { type: 'queue_full', limit: MAX_PENDING_PER_VIEW };
      }
      const item = { id: makeId('q'), messageId, text: clean, enqueuedAt: now(), status: 'queued' };
      rec.pending.push(item);
      return { type: 'queued', item };
    }
    const run = _createRun(rec, clean, messageId);
    return { type: 'start', run };
  }

  function _createRun(rec, text, messageId) {
    const run = {
      runId: makeId('run'),
      messageId,
      text,
      viewKey: rec.viewKey,
      sessionId: rec.sessionId,
      startedAt: now(),
      stopReason: null,   // null | 'user'
      timeoutKind: null,  // null | 'total' | 'idle'
      controller: null,
      sessionKeyAtStart: rec.viewKey,
    };
    rec.activeRun = run;
    return run;
  }

  /** Start a queued/new message explicitly (manual send or queue resume). */
  function startRun(viewKey, text, { messageId = makeId('msg') } = {}) {
    const rec = ensureView(viewKey);
    if (rec.activeRun) return null;
    rec.queuePaused = false;
    return _createRun(rec, String(text), messageId);
  }

  function attachController(viewKey, runId, controller) {
    const rec = views.get(viewKey);
    if (rec?.activeRun?.runId === runId) rec.activeRun.controller = controller;
  }

  function markTimeout(viewKey, runId, kind) {
    const run = views.get(viewKey)?.activeRun;
    if (run && run.runId === runId) run.timeoutKind = kind;
  }

  /**
   * User pressed Stop: mark reason='user' on the live run record, pause queue auto-drain,
   * return info for the caller to invoke /api/cancel + controller.abort().
   */
  function requestUserStop(viewKey) {
    const rec = views.get(viewKey);
    const run = rec?.activeRun;
    if (!rec || !run) return null;
    run.stopReason = 'user';
    rec.queuePaused = true;
    return { sessionId: run.sessionId || rec.sessionId, controller: run.controller || null, run };
  }

  function resumeQueue(viewKey) {
    const rec = views.get(viewKey);
    if (rec) rec.queuePaused = false;
  }

  /** Clear active run only if runId matches; leaves stale completions harmless. */
  function finishRun(viewKey, runId) {
    const rec = views.get(viewKey);
    if (!rec || !rec.activeRun || rec.activeRun.runId !== runId) return null;
    const finished = rec.activeRun;
    rec.activeRun = null;
    return finished;
  }

  /** Atomically claim next queued item if allowed to run (idempotent single consumer). */
  function claimNextQueued(viewKey) {
    const rec = views.get(viewKey);
    if (!rec || rec.activeRun || rec.queuePaused) return null;
    const item = rec.pending.find((p) => p.status === 'queued');
    if (!item) return null;
    rec.pending = rec.pending.filter((p) => p.id !== item.id);
    const run = _createRun(rec, item.text, item.messageId);
    return { item, run };
  }

  function getPending(viewKey) {
    return (views.get(viewKey)?.pending || []).map((p) => ({ ...p }));
  }

  /** Only items owned by this view can be steered (prevents cross-session steering). */
  function beginSteer(viewKey, itemId) {
    const rec = views.get(viewKey);
    const item = rec?.pending.find((p) => p.id === itemId);
    if (!rec || !item || item.status !== 'queued') return null;
    item.status = 'steering';
    const sid = rec.sessionId || rec.activeRun?.sessionId || null;
    return { item: { ...item }, sessionId: sid };
  }

  function completeSteer(viewKey, itemId, ok) {
    const rec = views.get(viewKey);
    if (!rec) return false;
    const idx = rec.pending.findIndex((p) => p.id === itemId);
    if (idx < 0) return false;
    if (ok) rec.pending.splice(idx, 1);
    else rec.pending[idx].status = 'queued';
    return true;
  }

  function removePending(viewKey, itemId) {
    const rec = views.get(viewKey);
    if (!rec) return false;
    const before = rec.pending.length;
    rec.pending = rec.pending.filter((p) => p.id !== itemId);
    return rec.pending.length !== before;
  }

  function clearPending(viewKey) {
    const rec = views.get(viewKey);
    if (!rec) return;
    rec.pending = [];
  }

  function resetAll() {
    views.clear();
  }

  return {
    ensureView, getView, findOrCreateSessionView, findViewBySession, bindSessionId,
    submitOrQueue, startRun, attachController, markTimeout, requestUserStop,
    resumeQueue, finishRun, claimNextQueued, getPending, beginSteer, completeSteer,
    removePending, clearPending, resetAll,
  };
}
