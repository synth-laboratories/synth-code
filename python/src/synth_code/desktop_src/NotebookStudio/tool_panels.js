// The panels of an agent's tool: bars, a table or a few numbers over the rows its sources give.
// `look.act(method, args)` is null while the tool is stopped; the rows are then only to read.
const NotebookToolPanels = (() => {
  "use strict";

  const FIRST_ROWS = 8;
  const { scoreText } = NotebookExperimentOutputs;
  const finite = value => typeof value === "number";
  // `row` and the other column names of a source, as every view writes them.
  const nameOf = column => NotebookViews.column(column);

  // Where a row's bar starts and ends on a line that always holds zero.
  function scale(values) {
    const low = Math.min(0, ...values), high = Math.max(0, ...values), reach = high - low || 1;
    return { zero: -low / reach * 100, bar: value => ({ left: (Math.min(0, value) - low) / reach * 100, width: Math.abs(value) / reach * 100 }) };
  }

  function counted(panel) {
    const { rows, rows_total: all, shown, matched, total, view } = panel;
    if (view.filter) return `${rows.length} of ${all}`;
    if (shown < matched) return `First ${shown.toLocaleString("en-US")} of ${matched.toLocaleString("en-US")}`;
    return matched < total ? `${matched} of ${total}` : String(total);
  }

  const filterWords = ({ label, min, max }) => [label, min === null ? null : `≥ ${NotebookViews.number(min)}`,
    max === null ? null : `≤ ${NotebookViews.number(max)}`].filter(Boolean).join(" · ");

  function sortHeader(ui, panel, by, text, look) {
    const { h, button } = ui, { sort } = panel.view, mine = sort.by === by;
    if (!look.act) return h("span", { class: "column" }, text);
    const next = !mine ? { by, descending: by === "value" } : sort.descending === (by === "value") ? { by, descending: !sort.descending } : { by: "given" };
    const control = button(text, () => look.act("sort", next), "quiet column" + (mine ? " sorted" : ""));
    control.setAttribute("aria-label", `Sort by ${text}`);
    if (mine) control.append(h("span", { "aria-hidden": "true" }, sort.descending ? " ↓" : " ↑"));
    return control;
  }

  function list(ui, panel, definition, look) {
    const { h } = ui, { view, unit } = panel, bars = panel.type === "synth.bars";
    const signed = definition.value === "delta";
    // A filter hides rows; it does not change how the rest are written or drawn.
    if (!view.filter || look.open.measured?.revision !== panel.data_revision)
      look.open.measured = { revision: panel.data_revision, values: panel.rows.map(row => row.value).filter(finite) };
    const { values } = look.open.measured, write = scoreText(values);
    const text = value => finite(value) ? (signed && value > 0 ? "+" : "") + write(value) : NotebookViews.word(value);
    const line = bars ? scale(values) : null;
    const chosen = panel.rows.findIndex(row => row.id === view.selected);
    const whole = look.open.whole || chosen >= FIRST_ROWS || panel.rows.length <= FIRST_ROWS + 1;
    const shown = whole ? panel.rows : panel.rows.slice(0, FIRST_ROWS);
    const bar = value => {
      const track = h("span", { class: "track" + (signed ? " signed" : "") }), zero = h("span", { class: "zero" });
      zero.style.left = line.zero + "%";
      if (finite(value) && value !== 0) {
        const mark = h("span", { class: "bar" + (signed ? value < 0 ? " loss" : " gain" : "") }), { left, width } = line.bar(value);
        mark.style.left = left + "%";
        mark.style.width = Math.max(width, 1.5) + "%";
        track.append(mark);
      }
      if (line.zero > 0) track.append(zero);
      return track;
    };
    const rows = shown.map((row, index) => {
      const selected = row.id === view.selected;
      const valueTone = !finite(row.value) ? " warn" : signed && row.value !== 0 ? (row.value > 0 ? " good" : " bad") : "";
      const cells = [h("span", { class: "name", title: row.label }, row.label), bars ? bar(row.value) : null,
        h("span", { class: "value" + valueTone, title: finite(row.value) ? String(row.value) : null }, text(row.value))];
      const stripe = index % 2 === 1 ? " row-alt" : "";
      if (!look.act) return h("div", { class: "tool-row" + stripe }, cells);
      const control = ui.button("", () => look.act(...(selected ? ["clear_selection", {}] : ["select", { row: row.id }])),
        "tool-row" + stripe + (selected ? " selected" : ""));
      control.append(...cells.filter(Boolean));
      control.setAttribute("aria-pressed", String(selected));
      control.dataset.focus = `${panel.id}/${row.id}`;
      return control;
    });
    const title = nameOf(definition.value) + (unit ? ` (${unit})` : "");
    return h("div", { class: "tool-rows" + (bars ? " bars" : ""), role: "group", "aria-label": panel.title, onkeydown: arrows },
      h("div", { class: "tool-head" }, sortHeader(ui, panel, "label", nameOf(definition.label), look), bars ? h("span") : null,
        sortHeader(ui, panel, "value", title, look)),
      rows.length ? rows : h("span", { class: "status" }, "No rows"),
      whole ? null : ui.button(`All ${panel.rows.length} rows`, () => { look.open.whole = true; return ui.refresh(); }, "quiet more-rows"));
  }

  function arrows(event) {
    const step = { ArrowDown: 1, ArrowUp: -1 }[event.key], rows = [...event.currentTarget.querySelectorAll("button.tool-row")], at = rows.indexOf(event.target);
    if (!step || at < 0) return;
    event.preventDefault();
    rows[Math.max(0, Math.min(rows.length - 1, at + step))].focus();
  }

  function metrics(ui, panel, look) {
    const { h } = ui, write = scoreText(panel.rows.map(row => row.value).filter(finite));
    return h("div", { class: "metrics" }, panel.rows.map(row => {
      const selected = row.id === panel.view.selected;
      const content = [h("span", { class: "status metric-label" }, row.label),
        h("strong", { class: finite(row.value) ? "metric lead" : "warn", title: finite(row.value) ? String(row.value) : null },
          finite(row.value) ? write(row.value) : NotebookViews.word(row.value))];
      if (!look.act) return h("div", { class: "stack metric-card" }, content);
      const control = ui.button("", () => look.act(...(selected ? ["clear_selection", {}] : ["select", { row: row.id }])),
        "item metric-card" + (selected ? " selected" : ""));
      control.append(h("span", { class: "stack" }, content));
      control.setAttribute("aria-pressed", String(selected));
      control.dataset.focus = `${panel.id}/${row.id}`;
      return control;
    }));
  }

  // The filter of a panel: closed it is one word, set it says what it keeps.
  function filter(ui, panel, look) {
    const { h, button, input } = ui, { open } = look;
    if (!look.act) return null;
    if (panel.view.filter) {
      const clear = button(filterWords(panel.view.filter) + " ×", () => { open.typing = false; return look.act("clear_filter", {}); }, "chip selected");
      clear.setAttribute("aria-label", "Clear filter " + filterWords(panel.view.filter));
      return clear;
    }
    if (!open.typing) return panel.rows_total > FIRST_ROWS ? button("Filter", () => { open.typing = true; open.focus = true; return ui.refresh(); }, "quiet") : null;
    const box = input("", "Filter");
    box.type = "search";
    box.dataset.focus = `${panel.id}/filter`;
    box.addEventListener("keydown", event => {
      if (event.isComposing) return;
      if (event.key === "Escape") { event.stopPropagation(); open.typing = false; void ui.refresh(); }
      if (event.key === "Enter" && box.value.trim()) { open.typing = false; void ui.action(() => look.act("filter", { label: box.value.trim() })); }
    });
    if (open.focus) { open.focus = false; ui.onMount(() => box.focus()); }
    return h("span", { class: "tool-filter" }, box);
  }

  function message(ui, panel, look) {
    const { h, row, button } = ui, { draft } = panel.view;
    if (!draft || !look.act) return null;
    return h("div", { class: "tool-message" }, h("p", {}, draft),
      row(button("Open message", look.send, "primary"), button("Dismiss", () => look.act("drop_draft", {}), "quiet")));
  }

  function draw(ui, panel, definition, look) {
    const { h, row, status } = ui;
    // A list has its unit in the heading of its values; numbers that stand alone have it here, once.
    const alone = panel.type === "synth.metrics", said = [alone ? panel.unit : "", counted(panel)].filter(Boolean).join(" · ");
    return h("section", { class: "card tool-panel", "data-panel": panel.id },
      row(h("h3", { title: panel.title }, panel.title), status(said), filter(ui, panel, look)),
      alone ? metrics(ui, panel, look) : list(ui, panel, definition, look),
      message(ui, panel, look));
  }

  return { draw };
})();
