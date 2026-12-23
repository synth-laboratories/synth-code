// What an outline block holds besides its words: a view or an agent's tool. Each kind has one mark,
// one page that opens it, and one row in a list.
const NotebookBlockKinds = (() => {
  "use strict";

  const SVG = "http://www.w3.org/2000/svg";
  const KINDS = {
    view: { name: "View", panel: "views", patch: id => ({ viewID: id, draft: null }),
      paths: ["M3 13.5V8.5", "M8 13.5V2.5", "M13 13.5V6"] },
    widget: { name: "Agent tool", panel: "widgets", patch: id => ({ toolID: id }),
      paths: ["M1.75 4a1.5 1.5 0 0 1 1.5-1.5h9.5a1.5 1.5 0 0 1 1.5 1.5v8a1.5 1.5 0 0 1-1.5 1.5h-9.5a1.5 1.5 0 0 1-1.5-1.5z",
        "M4.75 6l2 2-2 2", "M8.75 10h2.5"] },
  };

  function mark(kind) {
    const icon = document.createElementNS(SVG, "svg");
    for (const [name, value] of Object.entries({ viewBox: "0 0 16 16", width: 14, height: 14, class: "kind-mark",
      "aria-hidden": "true" })) icon.setAttribute(name, String(value));
    for (const d of KINDS[kind].paths) {
      const path = document.createElementNS(SVG, "path");
      path.setAttribute("d", d);
      icon.append(path);
    }
    return icon;
  }

  // The outline's own controls for a block that holds something. `leave` keeps an edit first.
  function outlineRow(ui, block, leave) {
    const kind = KINDS[block.holds];
    const open = ui.button("Open", async () => { await leave(); await ui.show(kind.panel, kind.patch(block.id)); }, "quiet");
    open.setAttribute("aria-label", `Open ${block.text}`);
    open.title = kind.name;
    // The row's own click starts an edit and draws the row again.
    return { mark: mark(block.holds), inside: block.holds === "view" ? NotebookViews.inPlace(ui, block.id) : null, open: ui.h("span", { class: "outline-open", onclick: event => event.stopPropagation() }, open) };
  }

  // One thing in a list: its mark, its name, where it is, and at most one state.
  function entry(ui, kind, { id, title, where, state = null }) {
    const { h, button, show } = ui;
    const control = button("", () => show(KINDS[kind].panel, KINDS[kind].patch(id)), "item kind-row");
    control.append(mark(kind), h("span", { class: "kind-title", title }, title), state || "", h("span", { class: "kind-where" }, where));
    return control;
  }

  return { entry, mark, outlineRow };
})();
if (typeof globalThis !== "undefined") globalThis.NotebookBlockKinds = NotebookBlockKinds;
