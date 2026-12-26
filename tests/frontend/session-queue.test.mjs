import test from 'node:test';
import assert from 'node:assert/strict';
import {
  createRunQueueStore,
  resolveAbortOutcome,
} from '../../web/assets/js/lib/session-queue.js';

function makeStore() {
  let n = 0;
  return createRunQueueStore({
    makeId: (p = 'id') => `${p}-${++n}`,
    now: () => 1700000000000,
  });
}

test('cross-session pending queues are strictly isolated', () => {
  const s = makeStore();
  const a = s.submitOrQueue('draft-A', 'first in A', { sessionId: null });
  assert.equal(a.type, 'start');
  const q1 = s.submitOrQueue('draft-A', 'queued A1');
  const q2 = s.submitOrQueue('draft-A', 'queued A2');
  assert.equal(q1.type, 'queued');

  // View B has no pending items, and cannot steer A's items even with the id.
  assert.equal(s.getPending('draft-B').length, 0);
  assert.equal(s.beginSteer('draft-B', q1.item.id), null);
  assert.deepEqual(s.getPending('draft-A').map((x) => x.text), ['queued A1', 'queued A2']);

  // Separate sessions can run in parallel.
  const bRun = s.submitOrQueue('sess-B', 'run in B');
  assert.equal(bRun.type, 'start');
  assert.notEqual(bRun.run.runId, a.run.runId);
});

test('draft view assigning real session_id never orphans queued messages', () => {
  const s = makeStore();
  s.submitOrQueue('draft-1', 'turn 1');
  s.submitOrQueue('draft-1', 'turn 2');
  s.submitOrQueue('draft-1', 'turn 3');

  // First SSE frame carries real session id before [DONE] (and before user switches views).
  s.bindSessionId('draft-1', 'sess-999');
  assert.equal(s.getView('draft-1').sessionId, 'sess-999');

  const finished = s.finishRun('draft-1', s.getView('draft-1').activeRun.runId);
  assert.equal(finished.text, 'turn 1');

  // Same viewKey owns remaining items even after backend id assignment.
  const c1 = s.claimNextQueued('draft-1');
  assert.equal(c1.item.text, 'turn 2');
  assert.equal(c1.run.sessionId, 'sess-999');
  // Second claim while c1 is active must be refused (single consumer).
  assert.equal(s.claimNextQueued('draft-1'), null);

  s.finishRun('draft-1', c1.run.runId);
  const c2 = s.claimNextQueued('draft-1');
  assert.equal(c2.item.text, 'turn 3');
  s.finishRun('draft-1', c2.run.runId);
  assert.equal(s.claimNextQueued('draft-1'), null);
  assert.equal(s.getPending('draft-1').length, 0);
});

test('user stop records user reason on the run object, pauses queue, and resumes explicitly', () => {
  const s = makeStore();
  const started = s.submitOrQueue('draft-S', 'long task');
  s.submitOrQueue('draft-S', 'queued after stop');
  const controller = new AbortController();
  s.attachController('draft-S', started.run.runId, controller);

  const stopInfo = s.requestUserStop('draft-S');
  assert.equal(stopInfo.run.stopReason, 'user');
  assert.equal(stopInfo.controller, controller);
  controller.abort('user');
  assert.equal(resolveAbortOutcome({ errorName: 'AbortError', stopReason: started.run.stopReason, timeoutKind: null }), 'user_stopped');

  s.finishRun('draft-S', started.run.runId);
  // User pressed Stop -> must NOT auto-fire the next queued message.
  assert.equal(s.claimNextQueued('draft-S'), null);
  s.resumeQueue('draft-S');
  const next = s.claimNextQueued('draft-S');
  assert.equal(next.item.text, 'queued after stop');
});

test('timeout kinds stay distinct from user stop', () => {
  const s = makeStore();
  s.submitOrQueue('v1', 'hello');
  s.markTimeout('v1', 'wrong-id', 'idle');
  assert.equal(s.getView('v1').activeRun.timeoutKind, null);
  s.markTimeout('v1', s.getView('v1').activeRun.runId, 'idle');
  assert.equal(resolveAbortOutcome({ errorName: 'AbortError', stopReason: null, timeoutKind: 'idle' }), 'idle_timeout');
  assert.equal(resolveAbortOutcome({ errorName: 'AbortError', stopReason: null, timeoutKind: 'total' }), 'total_timeout');
  assert.equal(resolveAbortOutcome({ errorName: 'TypeError', stopReason: null, timeoutKind: null }), 'error');
});

test('stale finishRun cannot clear a newer active run; submitOrQueue returns queue_full at cap', () => {
  const s = makeStore();
  const r1 = s.startRun('v', 'one');
  assert.equal(s.finishRun('v', 'nonexistent'), null);
  assert.equal(s.getView('v').activeRun.runId, r1.runId);
  assert.equal(s.finishRun('v', r1.runId).runId, r1.runId);
  assert.equal(s.finishRun('v', r1.runId), null);

  s.startRun('v', 'active');
  for (let i = 0; i < 50; i++) {
    const r = s.submitOrQueue('v', `q${i}`);
    assert.equal(r.type, 'queued');
  }
  assert.equal(s.submitOrQueue('v', 'overflow').type, 'queue_full');
});

test('steer flow supports next_step/next_turn lifecycle without leaking across views', () => {
  const s = makeStore();
  s.submitOrQueue('v1', 'running');
  const q = s.submitOrQueue('v1', 'adjust direction');

  const b = s.beginSteer('v1', q.item.id);
  assert.equal(b.item.text, 'adjust direction');
  assert.equal(b.sessionId, null); // draft view has no sid yet -> caller must reject with hint
  // While steering in-flight, cannot double-steer same item.
  assert.equal(s.beginSteer('v1', q.item.id), null);
  // Failure restores item to queued so it is not lost.
  s.completeSteer('v1', q.item.id, false);
  assert.equal(s.getPending('v1')[0].status, 'queued');

  // Success removes item.
  s.bindSessionId('v1', 'sess-1');
  assert.equal(s.beginSteer('v1', q.item.id).sessionId, 'sess-1');
  s.completeSteer('v1', q.item.id, true);
  assert.equal(s.getPending('v1').length, 0);

  // Remove / clear helpers.
  const q2 = s.submitOrQueue('v1', 'remove me');
  assert.equal(s.removePending('v1', q2.item.id), true);
  assert.equal(s.removePending('v1', q2.item.id), false);
  s.submitOrQueue('v1', 'clear me');
  s.clearPending('v1');
  assert.equal(s.getPending('v1').length, 0);
});
