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
  // Where the limits of an inserted or drafted claim are recorded. A plain source edit has none to show.
  const SCOPES = {recorded: ['Scope recorded', ''], on_question: ['Scope from question', ''],
    not_recorded: ['Scope not recorded', 'warn'], unavailable: ['Scope unavailable', 'warn']};
  function scopeMarks({status, button, navigate}, scope, choices) {
    if (!scope) return [];
    const question = choices.find(({block}) => block.id === scope.question_id);
    return [status(...SCOPES[scope.state]), question ? button('Question · ' + NotebookMath.line(question.block.text).slice(0, 56),
      () => navigate(question.page.id, question.block.id), 'quiet') : null];
  }
  // Why a later build asks. A first build asks for all it holds.
  const ASKED = [['tool', 'Tools changed', 'warn'], ['option', 'Options changed', 'warn'],
    ['claims', 'Claims need review', 'warn'], ['input_changed', 'Changed elsewhere', 'warn'],
    ['input_added', 'New inputs', 'warn'], ['input_removed', 'Inputs gone', 'warn']];
  const askedWords = asks => ASKED.map(([kind, word, tone]) =>
    [word, tone, asks.filter(ask => ask.kind === kind).map(ask => ask.name.replaceAll('_', ' '))])
    .filter(([, , names]) => names.length);
  // What the check found that is no issue: the notebook line it names, and its place in the paper.
  function noticeCard({h, card, button, row, status, state, refresh, navigate}, notices, choices, place, openFile, most) {
    if (!notices.length) return null;
    const listed = state.allNotices ? notices : notices.slice(0, most);
    const named = new Map(choices.map(choice => [choice.block.id, choice]));
    return card('Information', h('div', {class: 'list', 'data-notices': notices.length}, ...listed.map(item => {
      const found = named.get(item.target);
      const words = found ? found.page.title + ' · ' + NotebookMath.line(found.block.text) : '';
      const open = found ? button('Open', () => navigate(found.page.id, found.block.id), 'quiet') : null;
      open?.setAttribute('aria-label', 'Open ' + words.slice(0, 80));
      return h('div', {class: 'stack'}, status(item.label),
        found ? h('div', {title: words, style: 'overflow:hidden;text-overflow:ellipsis;white-space:nowrap'}, words) : null,
        row(open, button(place(item), () => openFile(item.file, item.line), 'quiet')));
    })), listed.length < notices.length ? button('All ' + notices.length,
      () => { state.allNotices = true; return refresh(); }, 'quiet') : null);
  }
  return {noticeCard, insertBlock, insertInline, sourceDiff, scopeMarks, askedWords};
})();
if (typeof globalThis !== "undefined") globalThis.NotebookPaperSource = NotebookPaperSource;
