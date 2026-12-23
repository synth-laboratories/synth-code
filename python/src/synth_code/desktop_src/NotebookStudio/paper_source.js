// What a change does to TeX source: where an insertion goes, which lines differ, and what a build asks.
const NotebookPaperSource = (() => {
  "use strict";
  function insertBlock(existing, snippetText, cursorStart, cursorEnd) {
    const block = String(snippetText || '').trim();
    const hasCursor = Number.isInteger(cursorStart) && Number.isInteger(cursorEnd) &&
      (cursorStart > 0 || cursorEnd > 0);
    if (hasCursor) {
      const before = existing.slice(0, cursorStart);
      const after = existing.slice(cursorEnd);
      const lead = before.length && !before.endsWith('\n') ? '\n' : '';
      const trail = after.length && !after.startsWith('\n') ? '\n' : '';
      return before + lead + block + trail + after;
    }
    const endDoc = existing.lastIndexOf('\\end{document}');
    if (endDoc >= 0) {
      const before = existing.slice(0, endDoc);
      const lead = before.length && !before.endsWith('\n') ? '\n' : '';
      return before + lead + block + '\n\n' + existing.slice(endDoc);
    }
    const lead = existing.length && !existing.endsWith('\n') ? '\n\n' : (existing.length ? '\n' : '');
    return existing + lead + block + '\n';
  }
  function insertInline(existing, token, cursorStart, cursorEnd) {
    const hasCursor = Number.isInteger(cursorStart) && Number.isInteger(cursorEnd) &&
      (cursorStart > 0 || cursorEnd > 0);
    if (hasCursor) return existing.slice(0, cursorStart) + token + existing.slice(cursorEnd);
    const endDoc = existing.lastIndexOf('\\end{document}');
    if (endDoc >= 0) return existing.slice(0, endDoc) + token + '\n' + existing.slice(endDoc);
    return existing + (existing.length && !/[\s\n]$/.test(existing) ? ' ' : '') + token;
  }
  // Changed lines with three lines around them. Distant changes stay separate passages.
  function sourceDiff({h, status}, before, after) {
    const old = before.split('\n'), next = after.split('\n');
    let head = 0, tail = 0;
    while (head < old.length && head < next.length && old[head] === next[head]) head++;
    while (tail < old.length - head && tail < next.length - head && old.at(-1 - tail) === next.at(-1 - tail)) tail++;
    const a = old.slice(head, old.length - tail), b = next.slice(head, next.length - tail);
    const aligned = a.length * b.length <= 250000;
    const common = aligned ? Array.from({length: a.length + 1}, () => new Uint32Array(b.length + 1)) : [];
    if (aligned) for (let i = a.length - 1; i >= 0; i--) for (let j = b.length - 1; j >= 0; j--)
      common[i][j] = a[i] === b[j] ? common[i + 1][j + 1] + 1 : Math.max(common[i + 1][j], common[i][j + 1]);
    const lines = old.slice(Math.max(0, head - 3), head).map(text => [' ', text]);
    let i = 0, j = 0, at = Math.max(1, head - 2);
    while (i < a.length || j < b.length) {
      if (aligned && i < a.length && j < b.length && a[i] === b[j]) { lines.push([' ', a[i++]]); j++; }
      else if (i < a.length && (!aligned || j >= b.length || common[i + 1][j] >= common[i][j + 1])) lines.push(['−', a[i++]]);
      else lines.push(['+', b[j++]]);
    }
    lines.push(...old.slice(old.length - tail, old.length - tail + 3).map(text => [' ', text]));
    const kept = (_, index) => lines.slice(Math.max(0, index - 3), index + 4).some(([mark]) => mark !== ' ');
    const block = h('pre', {class: 'code', 'aria-label': 'Source difference'});
    let open = false;
    lines.forEach(([mark, text], index) => {
      if (kept(null, index)) {
        if (!open) block.append(h('span', {class: 'muted'}, 'L' + at + '\n'));
        const tag = {'−': 'del', '+': 'ins', ' ': 'span'}[mark];
        const tone = {'−': 'tw-agent-del', '+': 'tw-agent-ins', ' ': 'muted'}[mark];
        block.append(h(tag, {class: tone}, mark + ' ' + text), '\n');
        open = true;
      } else open = false;
      if (mark !== '+') at++;
    });
    const count = mark => lines.filter(line => line[0] === mark).length;
    return [status('+' + count('+') + ' −' + count('−')), block];
  }
  // Why a later build asks. A first build asks for all it holds.
  const ASKED = [['tool', 'Tools changed', 'warn'], ['option', 'Options changed', 'warn'],
    ['claims', 'Claims need review', 'warn'], ['input_changed', 'Changed elsewhere', 'warn'],
    ['input_added', 'New inputs', 'warn'], ['input_removed', 'Inputs gone', 'warn']];
  const askedWords = asks => ASKED.map(([kind, word, tone]) =>
    [word, tone, asks.filter(ask => ask.kind === kind).map(ask => ask.name.replaceAll('_', ' '))])
    .filter(([, , names]) => names.length);
  return {insertBlock, insertInline, sourceDiff, askedWords};
})();
if (typeof globalThis !== "undefined") globalThis.NotebookPaperSource = NotebookPaperSource;
