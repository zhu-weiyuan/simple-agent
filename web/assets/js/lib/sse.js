// Spec-compliant incremental SSE decoder (POST body ReadableStream friendly).
// Pure JS: safe to unit-test in Node without DOM.

export function createSseParser() {
  let buffer = '';
  let dataLines = [];
  let ended = false;
  const stats = { events: 0, badJson: 0, comments: 0 };

  function flushEvent(out) {
    if (!dataLines.length) return;
    const payload = dataLines.join('\n');
    dataLines = [];
    if (payload.trim() === '[DONE]') {
      ended = true;
      out.push({ __doneMarker: true });
      return;
    }
    try {
      const obj = JSON.parse(payload);
      stats.events += 1;
      out.push(obj);
    } catch {
      stats.badJson += 1;
    }
  }

  function consumeLine(rawLine, out) {
    const line = rawLine.endsWith('\r') ? rawLine.slice(0, -1) : rawLine;
    if (line === '') {
      flushEvent(out);
      return;
    }
    if (line.startsWith(':')) {
      stats.comments += 1;
      return;
    }
    if (line.startsWith('data:')) {
      dataLines.push(line.slice(5).replace(/^ /, ''));
    }
  }

  return {
    stats,
    get ended() { return ended; },
    /** Feed a text chunk; returns decoded event objects since previous call. */
    push(chunk) {
      const out = [];
      if (chunk) buffer += String(chunk);
      let idx;
      while ((idx = buffer.indexOf('\n')) !== -1) {
        const line = buffer.slice(0, idx);
        buffer = buffer.slice(idx + 1);
        consumeLine(line, out);
        if (ended) break;
      }
      return out;
    },
    /** Flush remaining partial buffer at EOF (calls [DONE] or last unterminated frame). */
    end() {
      const out = [];
      if (buffer) {
        consumeLine(buffer, out);
        buffer = '';
      }
      flushEvent(out);
      return out;
    },
  };
}
