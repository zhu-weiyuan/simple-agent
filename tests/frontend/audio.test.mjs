import test from 'node:test';
import assert from 'node:assert/strict';
import { resampleToPcm16, concatInt16Arrays, mergeTranscript } from '../../web/assets/js/lib/audio.js';

test('resampleToPcm16 keeps 16kHz length and scales amplitude', () => {
  const src = new Float32Array([0, 0.5, -0.5, 1.0]);
  const out = resampleToPcm16(src, 16000, 16000);
  assert.equal(out.length, 4);
  assert.equal(out[0], 0);
  assert.ok(Math.abs(out[1] - 16383) <= 2);
  assert.equal(out[3], 32767);
});

test('resampleToPcm16 downsamples 48kHz to 16kHz with expected ratio', () => {
  const src = new Float32Array(4800).fill(0.5);
  const out = resampleToPcm16(src, 48000, 16000);
  assert.ok(Math.abs(out.length - 1600) <= 1);
  for (const v of out) assert.ok(Math.abs(v - 16383) < 20);
});

test('concatInt16Arrays joins chunk buffers in order', () => {
  const joined = concatInt16Arrays([new Int16Array([1, 2]), new Int16Array([]), new Int16Array([3])]);
  assert.deepEqual(Array.from(joined), [1, 2, 3]);
});

test('mergeTranscript handles CJK/English spacing and max length', () => {
  assert.equal(mergeTranscript('你好', '红米手机'), '你好红米手机');
  assert.equal(mergeTranscript('hello', 'world'), 'hello world');
  assert.equal(mergeTranscript('请问', 'REDMI Note 18 的电池'), '请问 REDMI Note 18 的电池');
  assert.equal(mergeTranscript('   ', '  电池多大 '), '电池多大');
  assert.equal(mergeTranscript('', '', 4000), '');
  assert.equal(mergeTranscript('a', 'b', 2), 'a ');
});
