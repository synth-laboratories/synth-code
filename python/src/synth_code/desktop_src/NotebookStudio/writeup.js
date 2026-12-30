// A write-up reads like a short paper. Every sentence opens the places its numbers came from,
// and a sentence whose evidence moved says so beside its new wording.
Studio.register("writeup", async function render(ui) {
  const {root, state, project, h, row, card, button, status, field, input, select, call, changed, refresh,
    navigate, show, choose, notice} = ui;
  const FINDINGS = {
    private_name: "Private name", local_path: "Local path", secret: "Key or password", private_source: "Private source",
    source_unpublished: "Source not published", publication_unknown: "Publication unknown",
    licence_missing: "No licence", evidence_not_current: "Evidence not current", evidence_not_read: "Evidence not read",
    number_not_in_evidence: "Number not in evidence", number_meaning_not_checked: "Number found, meaning not checked",
    sentence_out_of_date: "Sentence out of date", contrary_not_on_page: "Contrary evidence not on the page"
  };
  const REVIEW = {unsupported: "Unsupported", stronger_than_evidence: "Stronger than the evidence",
    missing_limit: "Limit missing", missing_failed_attempt: "Failed attempt missing"};
  const NOT_REVIEWED = {not_asked: "Advisor not asked", advisor_off: "Advisor off", advisor_unavailable: "Advisor unavailable",
    advisor_late: "Advisor not finished", advisor_failed: "Advisor failed", advisor_reply_invalid: "Reply not readable"};
  const CHANGES = {changed: "Stale", evidence_changed: "Stale", left_out: "No longer supported",
    gone: "No longer in the record", added: "New"};
  const ACCEPTABLE = new Set(["source_unpublished", "publication_unknown", "licence_missing",
    "number_meaning_not_checked", "contrary_not_on_page"]);
  if (!state.form) state.form = {authors: "", rights: "", names: ""};
  const list = text => text.split(",").map(item => item.trim()).filter(Boolean);
  const lookup = (table, key) => {
    if (!Object.hasOwn(table, key)) throw new Error("Unknown write-up state");
    return table[key];
  };

  const capital = text => text[0].toUpperCase() + text.slice(1);

  // A long name breaks after a dot, a slash or an underscore and nowhere else.
  const name = text => h("code", {}, text.split(/(?<=[._/])/).flatMap(part => [part, h("wbr")]));
  const inline = text => text.split(/`([^`\n]+)`/).map((part, index) => index % 2 ? name(part) : NotebookMath.inline(h, part));
  const rich = text => h("p", {class: "math-prose"}, inline(text));
  function difference(runs) {
    return h("p", {class: "math-prose", "aria-label": "Difference"}, runs.flatMap(([how, text]) => [
      how === "removed" ? h("del", {}, text) : how === "added" ? h("ins", {}, text) : text, " "]));
  }
  function column(...children) {
    const body = h("article", {class: "stack", "aria-label": "Write-up"}, ...children);
    body.style.maxWidth = "640px"; body.style.width = "100%"; body.style.margin = "0 auto";
    return body;
  }
  function heading(text) {
    const title = h("h3", {}, text);
    title.style.marginTop = "12px";
    return title;
  }
  // One number per file for the whole page, as in a paper.
  const files = new Map();
  const cite = path => {
    if (!files.has(path)) files.set(path, files.size + 1);
    return `[${files.get(path)}]`;
  };
  function places(items) {
    if (!items.length) return null;
    const count = items.reduce((sum, item) => sum + item.lines.length, 0);
    const cited = [...new Set(items.map(item => cite(item.path)))].join(" ");
    if (!count && !items.some(item => item.revision)) return h("div", {class: "small"}, cited);
    const unsure = items.some(item => item.lines.some(line => line.endsWith("meaning not checked)")));
    return h("details", {}, h("summary", {class: "small"},
      cited + (count ? ` · ${count} ${count === 1 ? "number" : "numbers"}` : "") + (unsure ? " · meaning not checked" : "")),
      items.map(item => h("div", {}, item.lines.map(line => h("div", {class: "small mono"}, line)),
        item.revision ? row(button("Open source", () => show("evidence", {revision: item.revision}), "quiet")) : null)));
  }
  function references() {
    if (!files.size) return null;
    return h("div", {class: "stack"}, heading("References"),
      [...files].map(([path, index]) => h("div", {class: "small"}, `[${index}] `, h("code", {}, path))));
  }
  function grid(table) {
    const caption = `writeup-${table.name}`;
    const cell = (tag, text, style) => {
      const box = h(tag, tag === "th" ? {scope: "col"} : {}, style === "code" ? name(text) : inline(text));
      box.style.textAlign = style === "number" ? "right" : "left";
      box.style.whiteSpace = style === "number" ? "nowrap" : "normal";
      if (style !== "number") Object.assign(box.style, {minWidth: "112px", overflowWrap: "break-word"});
      return box;
    };
    const box = h("div", {tabindex: "0", role: "region", "aria-labelledby": caption}, h("table", {},
      h("thead", {}, h("tr", {}, table.columns.map(item => cell("th", item.title, item.style === "code" ? "text" : item.style)))),
      h("tbody", {}, table.rows.map(line => h("tr", {}, line.map((text, index) => cell("td", text, table.columns[index].style)))))));
    box.style.overflowX = "auto";
    return h("div", {class: "stack"}, h("div", {class: "small", id: caption}, table.caption), box);
  }
  // Tables follow the last sentence of the results, as in the paper.
  function withTables(body, tables, sections) {
    return (index) => {
      if (sections[index] === "Evidence" && sections[index + 1] !== "Evidence") body.append(...tables.map(grid));
    };
  }
  function reviewed(review) {
    if (review.state === "not_reviewed") return row(h("span", {class: "pill muted"}, "Not reviewed"),
      h("span", {class: "small"}, lookup(NOT_REVIEWED, review.reason)));
    const count = review.findings.length, refused = review.refused.length;
    return row(h("span", {class: "pill " + (count ? "warn" : "good")}, "Reviewed by Advisor"),
      h("span", {class: "small"}, count === 1 ? "1 finding" : `${count} findings`),
      refused ? h("span", {class: "small"}, `${refused} refused`) : null);
  }
  function findings(review, sentence, edited) {
    return review.findings.filter(item => item.sentence_id === sentence).map(item =>
      row(h("span", {class: "pill warn"}, lookup(REVIEW, item.kind)), h("span", {class: "small"}, item.reason),
        edited ? h("span", {class: "pill muted"}, "Before your edit") : null));
  }

  function leftOut(items) {
    if (!items.length) return null;
    return h("details", {}, h("summary", {}, `Left out · ${items.length}`), h("div", {class: "stack"}, items.map(item =>
      h("div", {class: "reading-block"}, row(h("span", {class: "pill warn"}, capital(item.why)),
        item.detail ? h("span", {class: "small"}, item.detail) : null), rich(item.text)))));
  }

  const found = await call("writeup/status");
  if (found.state === "no_record") { root.append(status("No record")); return; }
  const pages = found.pages;
  if (state.page && !pages.some(page => page.id === state.page)) state.page = null;
  if (state.page === undefined && pages.length) state.page = pages.at(-1).id;
  const options = [...pages.map(page => [page.id, page.title]), ["", "New write-up"]];
  if (pages.length) root.append(field("Page", select(options, state.page || "", id => {
    Object.assign(state, {page: id || null, findings: null}); refresh();
  })));

  if (!state.page) {
    if (found.questions.length > 1) {
      if (!found.questions.some(item => item.id === state.question)) state.question = found.questions[0].id;
      root.append(field("Question", select(found.questions.map(item => [item.id, NotebookMath.line(item.title)]), state.question,
        id => { state.question = id; refresh(); })));
    }
    const params = found.questions.length > 1 ? {question_id: state.question} : {};
    const draft = await call("writeup/preview", params);
    const body = column(h("h2", {}, NotebookMath.brief(h, draft.title)), reviewed(draft.review));
    const tables = withTables(body, draft.tables, draft.sentences.map(item => item.section));
    let section = null;
    for (const [index, sentence] of draft.sentences.entries()) {
      if (sentence.section !== section) body.append(heading(section = sentence.section));
      const lines = sentence.sources.map(source => ({path: source.path, revision: null,
        lines: sentence.numbers.filter(item => !item.path || item.path === source.path)
          .map(item => `${item.text}: ${item.where}`)}));
      body.append(h("div", {}, rich(sentence.text), places(lines), findings(draft.review, sentence.id, false)));
      tables(index);
    }
    body.append(references() || "", leftOut(draft.left_out) || "", row(button("Create page", async () => {
      const page = await call("writeup/create", {digest: draft.digest, ...params});
      state.page = page.page_id;
      return changed();
    }, "primary")));
    root.append(body);
    return;
  }

  const page = await call("writeup/open", {page_id: state.page});
  const marks = new Map(page.changes.filter(item => item.kind !== "current").map(item => [item.sentence_id, item]));
  const update = async choice => {
    await call("writeup/update", {page_id: page.page_id, digest: page.digest, ...choice});
    state.findings = null;
    return changed();
  };
  function change(item) {
    const kept = item.kind === "changed" || item.edited && item.kind === "evidence_changed";
    return h("div", {class: "stack"}, row(h("span", {class: "pill warn"}, lookup(CHANGES, item.kind)),
      item.edited ? h("span", {class: "pill muted"}, "Edited by you") : null,
      item.left_out ? h("span", {class: "small"}, capital(item.left_out.why)) : null),
      item.kind === "changed" || item.kind === "added" ? difference(item.difference) : null,
      row(item.edited ? null : button(!item.new_text ? "Remove" : item.kind === "evidence_changed" ? "Use new evidence" : "Use new text", () => update({accept: [item.sentence_id]})),
        kept ? button(item.edited ? "Keep my text" : "Keep old text", () => update({keep: [item.sentence_id]}), "quiet") : null));
  }
  const body = column(h("h2", {}, page.title), reviewed(page.review));
  const tables = withTables(body, page.tables, page.blocks.map(item => item.section));
  for (const [index, block] of page.blocks.entries()) {
    if (block.kind === "heading") { body.append(heading(block.section)); continue; }
    const mark = marks.get(block.sentence_id);
    body.append(h("div", {}, rich(block.text), places(block.evidence.map(item => ({path: item.path, revision: item.revision,
      lines: item.places === "cited by the entry" ? [] : item.places.split("; ")}))),
      findings(page.review, block.sentence_id, block.edited), mark ? change(mark) : null));
    tables(index);
  }
  const added = page.changes.filter(item => item.kind === "added");
  if (added.length) body.append(heading("New in the record"), ...added.map(change));
  body.append(references() || "", leftOut(page.left_out) || "");
  root.append(body);

  const form = state.form;
  const share = () => ({page_id: page.page_id, rights: form.rights, names: list(form.names)});
  const text = (label, key) => field(label, input(form[key], "", value => { form[key] = value; state.findings = null; }));
  const panel = card("Share", row(text("Authors", "authors"), text("Licence", "rights")), text("Private names", "names"));
  const open = (state.findings || []).filter(item => !ACCEPTABLE.has(item.code));
  if (state.findings) panel.append(state.findings.length ? h("div", {class: "stack"}, state.findings.map(item =>
    h("div", {class: "reading-block"}, row(h("span", {class: "pill " + (ACCEPTABLE.has(item.code) ? "warn" : "bad")},
      lookup(FINDINGS, item.code)), h("span", {class: "small"},
      item.code === "sentence_out_of_date" ? lookup(CHANGES, item.detail) : item.detail)), item.sentence ? rich(item.sentence) : null,
      item.block_id ? row(button("Go to sentence", () => navigate(page.page_id, item.block_id), "quiet")) : null)))
    : row(h("span", {class: "pill good"}, "Nothing found")));
  panel.append(row(button("Check", async () => {
    state.findings = (await call("writeup/check", share())).findings;
    return refresh();
  }, state.findings ? "" : "primary"),
  button("LaTeX", async () => {
    const paper = await call("writeup/latex", {page_id: page.page_id, authors: list(form.authors), rights: form.rights});
    notice(paper.path, "good");
    return changed();
  }),
  state.findings && !open.length ? button("Export", async () => {
    const destination = await choose("save-file", "write-up.zip");
    if (!destination) return;
    await call("writeup/export", {...share(), destination, authors: list(form.authors),
      accepted: [...new Set(state.findings.map(item => item.code))]});
    notice("Exported", "good");
  }, "primary") : null));
  root.append(panel);
});
