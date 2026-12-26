// Dependency-free safe Markdown renderer for untrusted model output.
// Line-based block scanner: code blocks are extracted first into opaque slots so
// asterisks/underscores/links inside code never get formatted as Markdown.

const ESC_MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

export function escapeHtml(str) {
  return String(str ?? '').replace(/[&<>"']/g, (ch) => ESC_MAP[ch]);
}

function safeLink(rawHrefEscaped, labelHtml) {
  const raw = rawHrefEscaped.replace(/&amp;/g, '&').trim();
  if (/^(?:javascript|data|vbscript):/i.test(raw)) return labelHtml;
  if (!/^(?:https?:\/\/|\/(?!\/)|#)/i.test(raw)) return labelHtml;
  return `<a href="${escapeHtml(raw)}" target="_blank" rel="noopener noreferrer">${labelHtml}</a>`;
}

function renderInline(escaped) {
  let s = escaped;
  const inlineSlots = [];
  s = s.replace(/`([^`\n]+)`/g, (_m, code) => {
    inlineSlots.push(`<code>${code}</code>`);
    return `\u0002${inlineSlots.length - 1}\u0003`;
  });
  s = s.replace(/\[([^\]\n]+)\]\(([^)\n]+)\)/g, (_m, label, href) => safeLink(href, label));
  s = s.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
  s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>');
  s = s.replace(/~~([^~\n]+)~~/g, '<del>$1</del>');
  return s.replace(/\u0002(\d+)\u0003/g, (_m, i) => inlineSlots[Number(i)]);
}

function splitTableRow(line) {
  return line.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map((c) => c.trim());
}

function isTableSeparator(line) {
  return /^\s*\|?[\s:-]*\|[\s:|-]*\|?\s*$/.test(line) && line.includes('-');
}

function isBullet(line) { return /^\s*[-*+]\s+/.test(line); }
function isOrdered(line) { return /^\s*\d+\.\s+/.test(line); }
function isQuote(line) { return /^\s*>\s?/.test(line); }

function isSpecialStart(lines, i) {
  const l = lines[i] || '';
  if (!l.trim()) return true;
  return /^(?:#{1,3})\s+/.test(l) || /^```/.test(l) || isBullet(l) || isOrdered(l) || isQuote(l)
    || /^(?:---|\*\*\*)\s*$/.test(l) || /^\u0001\d+\u0002$/.test(l.trim())
    || (l.includes('|') && isTableSeparator(lines[i + 1] || ''));
}

export function renderMarkdown(text) {
  const srcLines = String(text ?? '').replace(/\r\n?/g, '\n').split('\n');
  const codeBlocks = [];
  const normalized = [];
  let fence = null;
  for (const line of srcLines) {
    if (line.trim().startsWith('```')) {
      if (fence === null) {
        fence = line.trim().slice(3).trim();
      } else {
        const lang = fence ? ` data-lang="${escapeHtml(fence)}"` : '';
        codeBlocks.push(`<pre class="md-code"${lang}><code>${escapeHtml(codeBlocks._buf.join('\n'))}</code></pre>`);
        fence = null;
        normalized.push('', `\u0001${codeBlocks.length - 1}\u0002`, '');
      }
      if (fence !== null) codeBlocks._buf = [];
      continue;
    }
    if (fence !== null) codeBlocks._buf.push(line);
    else normalized.push(line);
  }
  if (fence !== null && codeBlocks._buf?.length) {
    // Unclosed fence: still render buffered code safely.
    const lang = fence ? ` data-lang="${escapeHtml(fence)}"` : '';
    codeBlocks.push(`<pre class="md-code"${lang}><code>${escapeHtml(codeBlocks._buf.join('\n'))}</code></pre>`);
    normalized.push('', `\u0001${codeBlocks.length - 1}\u0002`, '');
  }

  const lines = normalized;
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) { i += 1; continue; }
    const trimmed = line.trim();

    if (/^\u0001\d+\u0002$/.test(trimmed)) {
      out.push(codeBlocks[Number(trimmed.slice(1, -1))] || '');
      i += 1; continue;
    }
    if (/^(?:---|\*\*\*)\s*$/.test(trimmed)) { out.push('<hr>'); i += 1; continue; }
    if (/^###\s+/.test(trimmed)) { out.push(`<h3>${renderInline(escapeHtml(trimmed.slice(4)))}</h3>`); i += 1; continue; }
    if (/^##\s+/.test(trimmed)) { out.push(`<h2>${renderInline(escapeHtml(trimmed.slice(3)))}</h2>`); i += 1; continue; }
    if (/^#\s+/.test(trimmed)) { out.push(`<h1>${renderInline(escapeHtml(trimmed.slice(2)))}</h1>`); i += 1; continue; }

    if (line.includes('|') && isTableSeparator(lines[i + 1] || '')) {
      const head = splitTableRow(line);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes('|')) {
        rows.push(splitTableRow(lines[i]));
        i += 1;
      }
      const thead = `<thead><tr>${head.map((c) => `<th>${renderInline(escapeHtml(c))}</th>`).join('')}</tr></thead>`;
      const tbody = `<tbody>${rows.map((r) => `<tr>${head.map((_, k) => `<td>${renderInline(escapeHtml(r[k] ?? ''))}</td>`).join('')}</tr>`).join('')}</tbody>`;
      out.push(`<div class="md-table-wrap"><table>${thead}${tbody}</table></div>`);
      continue;
    }

    if (isBullet(line)) {
      const items = [];
      while (i < lines.length && isBullet(lines[i])) {
        items.push(`<li>${renderInline(escapeHtml(lines[i].replace(/^\s*[-*+]\s+/, '')))}</li>`);
        i += 1;
      }
      out.push(`<ul>${items.join('')}</ul>`);
      continue;
    }
    if (isOrdered(line)) {
      const items = [];
      while (i < lines.length && isOrdered(lines[i])) {
        items.push(`<li>${renderInline(escapeHtml(lines[i].replace(/^\s*\d+\.\s+/, '')))}</li>`);
        i += 1;
      }
      out.push(`<ol>${items.join('')}</ol>`);
      continue;
    }
    if (isQuote(line)) {
      const qs = [];
      while (i < lines.length && isQuote(lines[i])) {
        qs.push(renderInline(escapeHtml(lines[i].replace(/^\s*>\s?/, ''))));
        i += 1;
      }
      out.push(`<blockquote>${qs.join('<br>')}</blockquote>`);
      continue;
    }

    const para = [];
    while (i < lines.length && !isSpecialStart(lines, i)) {
      para.push(renderInline(escapeHtml(lines[i])));
      i += 1;
    }
    if (!para.length) { para.push(renderInline(escapeHtml(line))); i += 1; }
    out.push(`<p>${para.join('<br>')}</p>`);
  }
  return out.join('\n');
}
