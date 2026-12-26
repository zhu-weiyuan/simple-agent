// Pure audio helpers for server-side ASR (Web Audio Float32 -> 16 kHz PCM16).

export const TARGET_SAMPLE_RATE = 16000;

export function resampleToPcm16(input, sourceRate, targetRate = TARGET_SAMPLE_RATE) {
  const src = input || new Float32Array(0);
  if (!sourceRate || sourceRate <= 0 || src.length === 0) return new Int16Array(0);
  const clamp = (v) => Math.max(-1, Math.min(1, v));

  if (sourceRate === targetRate) {
    const direct = new Int16Array(src.length);
    for (let i = 0; i < src.length; i += 1) {
      const sample = clamp(src[i]);
      direct[i] = sample < 0 ? sample * 0x8000 : sample * 0x7fff;
    }
    return direct;
  }

  const outputLength = Math.max(1, Math.round(src.length * targetRate / sourceRate));
  const output = new Int16Array(outputLength);
  const ratio = sourceRate / targetRate;
  for (let i = 0; i < outputLength; i += 1) {
    const pos = i * ratio;
    const left = Math.floor(pos);
    const right = Math.min(left + 1, src.length - 1);
    const weight = pos - left;
    const sample = clamp(src[left] * (1 - weight) + src[right] * weight);
    output[i] = sample < 0 ? sample * 0x8000 : sample * 0x7fff;
  }
  return output;
}

export function concatInt16Arrays(chunks) {
  const list = (chunks || []).filter((c) => c && c.length > 0);
  const total = list.reduce((sum, c) => sum + c.length, 0);
  const out = new Int16Array(total);
  let offset = 0;
  for (const c of list) {
    out.set(c, offset);
    offset += c.length;
  }
  return out;
}

function isCjk(ch) {
  if (!ch) return false;
  const code = ch.codePointAt(0);
  return (code >= 0x3000 && code <= 0x9fff) || (code >= 0xff00 && code <= 0xffef);
}

export function mergeTranscript(baseText, transcript, maxLength = 4000) {
  const left = String(baseText || '').trimEnd();
  const right = String(transcript || '').trim();
  if (!right) return left.slice(0, maxLength);
  if (!left) return right.slice(0, maxLength);
  const separator = isCjk(left[left.length - 1]) && isCjk(right[0]) ? '' : ' ';
  return `${left}${separator}${right}`.slice(0, maxLength);
}
