import test from 'node:test';
import assert from 'node:assert/strict';
import { createSseParser } from '../../web/assets/js/lib/sse.js';
import { renderMarkdown } from '../../web/assets/js/lib/markdown.js';

test('SSE parser handles split chunks, CRLF, heartbeats, multi-line data and authoritative [DONE]', () => {
  const p = createSseParser();
  const got = [];
  const chunks = [
    ': keep-alive\r\n\r',
    '\ndata: {"token":"你","session_id":"sess-1"}\r\n\r\n',
    'data: {\ndata: "token":',
    ' "好"\ndata: }\n\n',
    'data: {"final":true,"content":"你好"}\n\ndata: [DONE]\n\n',
    'data: {"after":"must-be-ignored"}\n\n',
  ];
  for (const c of chunks) {
    for (const ev of p.push(c)) {
      got.push(ev);
      if (ev.__doneMarker) break;
    }
    if (p.ended) break;
  }
  assert.equal(p.ended, true);
  const dataEvents = got.filter((e) => !e.__doneMarker);
  assert.equal(got.filter((e) => e.__doneMarker).length, 1);
  assert.equal(dataEvents.length, 3);
  assert.equal(dataEvents[0].session_id, 'sess-1');
  assert.equal(dataEvents[1].token, '好'); // multi-line data: joined with '\n' into valid JSON
  assert.equal(dataEvents[2].content, '你好');
  assert.ok(p.stats.comments >= 1);
});

test('SSE parser counts malformed JSON frames and skips them without throwing', () => {
  const p = createSseParser();
  const out = p.push('data: {broken json}\n\ndata: {"done":true}\n\n');
  assert.equal(out.length, 1);
  assert.equal(out[0].done, true);
  assert.equal(p.stats.badJson, 1);
  // Unterminated trailing frame is flushed by end()
  p.push('data: {"token":"tail"}');
  const tail = p.end();
  assert.equal(tail.length, 1);
  assert.equal(tail[0].token, 'tail');
});

test('Markdown escapes HTML, blocks javascript:/data: links and protects code contents', () => {
  const md = [
    '## 标题',
    '',
    '代码 `a * b` 和 **加粗** 不应互扰：',
    '',
    '```python',
    'x = 1 * 2  # not italic',
    'if a < b: print("hi")',
    '```',
    '',
    '[恶意](javascript:alert(1)) 和 [安全](https://example.com?a=1&b=2)',
    '',
    '<script>alert(1)</script>',
  ].join('\n');
  const html = renderMarkdown(md);
  assert.ok(html.includes('<h2>标题</h2>'));
  assert.ok(html.includes('<code>a * b</code>'));
  assert.ok(html.includes('<strong>加粗</strong>'));
  assert.ok(html.includes('x = 1 * 2'));
  assert.ok(!html.includes('<em>'));
  assert.ok(html.includes('a &lt; b'));
  assert.ok(!html.includes('href="javascript:'));
  assert.ok(html.includes('href="https://example.com?a=1&amp;b=2"'));
  assert.ok(!html.includes('<script>'));
});

test('Markdown renders tables and bullet/numbered lists', () => {
  const html = renderMarkdown('| 名称 | 值 |\n| --- | --- |\n| A | 1 |\n\n- 一\n- 二');
  assert.ok(html.includes('<table>'));
  assert.ok(html.includes('<th>名称</th>'));
  assert.ok(html.includes('<td>1</td>'));
  assert.ok(html.includes('<ul><li>一</li><li>二</li></ul>'));
});
