// Local Prism controls: ZIP import, stale-PDF state, clickable compiler errors, and SyncTeX jumps.
const NotebookPaperPrism = (() => {
  "use strict";

  function normalizeErrors(prismStatus, buildFaults) {
    const raw = [];
    if (Array.isArray(prismStatus?.compiler_errors)) raw.push(...prismStatus.compiler_errors);
    if (Array.isArray(buildFaults)) raw.push(...buildFaults);
    const seen = new Set();
    const out = [];
    for (const item of raw) {
      if (!item || typeof item !== "object") continue;
      const file = item.file || item.path || "";
      const line = Number(item.line) || 1;
      const message = String(item.message || "Error");
      const severity = item.severity === "warning" ? "warning" : "error";
      const key = file + ":" + line + ":" + severity + ":" + message;
      if (seen.has(key)) continue;
      seen.add(key);
      out.push({file, line, message, severity});
    }
    return out;
  }

  function errorRow(ui, item, openFile) {
    const {h, button} = ui;
    const tone = item.severity === "warning" ? "warn" : "bad";
    const place = item.file ? item.file + ":" + item.line : "L" + item.line;
    const control = button("", () => openFile(item.file, item.line), "item");
    control.append(
      h("div", {class: "row problem"},
        h("span", {class: "mark " + tone}),
        h("span", {class: "problem-name"}, item.message),
        h("span", {class: "grow"}, ""),
        h("span", {class: "muted small"}, place))
    );
    return control;
  }

  function renderErrors(ui, errors, openFile, context = {}) {
    const {h} = ui;
    const [first, ...rest] = errors || [];
    if (!first) return [];
    const here = first.file === context.file && !context.stale && context.saved;
    const sourceLine = here && typeof context.text === "string"
      ? context.text.split("\n")[first.line - 1]?.trim()
      : null;
    return [
      h("div", {class: "list", "aria-label": "Compiler errors"},
        errorRow(ui, first, openFile),
        sourceLine ? h("code", {class: "code"}, sourceLine) : null),
      rest.length
        ? h("details", {},
            h("summary", {}, rest.length + " more"),
            ...rest.map(item => errorRow(ui, item, openFile)))
        : null,
    ].filter(Boolean);
  }

  function statusBadges(ui, prismStatus) {
    if (!prismStatus || typeof prismStatus !== "object") return [];
    const {status} = ui;
    const badges = [];
    if (prismStatus.pdf_stale) badges.push(status("Stale PDF", "warn"));
    if (prismStatus.has_pdf && prismStatus.synctex_available) badges.push(status("SyncTeX", "good"));
    return badges;
  }

  function renderStrip(ui, prismStatus, openFile, handlers = {}) {
    const {h, button, row} = ui;
    const badges = statusBadges(ui, prismStatus);
    const controls = [
      ...badges,
      prismStatus?.has_pdf && prismStatus?.pdf_available && handlers.openLastPdf
        ? button("Last PDF", handlers.openLastPdf, "quiet")
        : null,
      handlers.toggleImport ? button("Import ZIP", handlers.toggleImport, "quiet") : null,
    ].filter(Boolean);
    const errors = normalizeErrors(prismStatus, handlers.buildFaults);
    const errorNodes = renderErrors(ui, errors, openFile, handlers.context || {});
    if (!controls.length && !errorNodes.length) return null;
    return h("section", {class: "stack prism-strip", "aria-label": "Prism status"},
      controls.length ? row(...controls) : null,
      ...errorNodes);
  }

  function renderImportForm(ui, run, openFile) {
    const {state, card, field, input, row, button, status, refresh} = ui;
    if (!state.prismImportOpen) return null;
    const zipField = input(state.prismZipPath || "", "paper.zip", v => { state.prismZipPath = v; });
    const dirField = input(state.prismTargetDir ?? "paper", "paper", v => { state.prismTargetDir = v; });
    const submit = button("Import", async () => {
      const zipPath = (state.prismZipPath || "").trim();
      if (!zipPath) return ui.notice("ZIP path required", "warn");
      const targetDir = (state.prismTargetDir ?? "paper").trim();
      const result = await run("prism_import", {zip_path: zipPath, target_dir: targetDir});
      state.prismImportOpen = false;
      state.prismZipPath = "";
      state.prismLastImport = result;
      if (result.root_tex) {
        state.root = result.root_tex;
        await ui.saveDraft("paper-root", result.root_tex);
        return openFile(result.root_tex, 1);
      }
      return refresh();
    }, "primary");
    return card("Import ZIP",
      row(field("ZIP path", zipField), field("Target folder", dirField)),
      row(submit, button("Cancel", () => { state.prismImportOpen = false; return refresh(); }, "quiet"),
        state.prismLastImport?.imported_count
          ? status(state.prismLastImport.imported_count + " files", "good")
          : null));
  }

  async function forwardJump(ui, run, viewPDF, opts) {
    const params = {
      path: opts.file,
      line: opts.line,
      ...(opts.buildId ? {build_id: opts.buildId} : {}),
    };
    const found = await run("synctex_forward", params);
    const buildId = found.build_id || opts.buildId;
    return viewPDF(buildId, Number(found.page), {x: Number(found.x), y: Number(found.y)});
  }

  async function inverseJump(ui, run, openFile, opts) {
    const params = {
      page: opts.page,
      x: opts.x,
      y: opts.y,
      ...(opts.buildId ? {build_id: opts.buildId} : {}),
    };
    const mapped = await run("synctex_inverse", params);
    ui.state.prismInverse = mapped;
    return openFile(mapped.file, Number(mapped.line) || 1);
  }

  function renderEvidenceJumps(ui, openFile, openFigure) {
    const {state, card, row, status, button, h, show, navigate, refresh} = ui;
    const inv = state.prismInverse;
    if (!inv || !Array.isArray(inv.evidence_links) || !inv.evidence_links.length) return null;
    const toneFor = value => ["current", "verified"].includes(value)
      ? "good"
      : ["missing", "withdrawn"].includes(value) ? "bad" : "warn";
    const jumpButton = link => {
      const jt = link.jump_target || {};
      if (link.kind === "lean" && jt.path) {
        return button("Proof", () => show("theory", {file: jt.path, name: jt.declaration}), "quiet");
      }
      if ((link.kind === "evidence" || link.kind === "figure") && jt.revision) {
        return button("Evidence", () => show("evidence", {revision: jt.revision}), "quiet");
      }
      if (link.kind === "figure" && jt.exists && openFigure) {
        return button("Figure", () => openFigure(jt.path), "quiet");
      }
      if (link.kind === "citation" && jt.path) {
        return button(jt.path + " #" + jt.line, () => openFile(jt.path, jt.line), "quiet");
      }
      return null;
    };
    return card("SyncTeX links",
      row(
        status(inv.file + ":L" + inv.line),
        inv.pdf_stale ? status("Stale PDF", "warn") : null,
        button("Clear", () => { state.prismInverse = null; return refresh(); }, "quiet")),
      h("div", {class: "list"}, ...inv.evidence_links.map(link =>
        h("div", {class: "item"}, row(
          h("span", {class: "pill"}, link.kind),
          status(link.status === "not_checked" ? "Not checked" : link.status, toneFor(link.status)),
          h("span", {class: "mono small grow"}, link.label),
          jumpButton(link),
          link.jump_target?.page_id && link.jump_target?.block_id
            ? button("Block", () => navigate(link.jump_target.page_id, link.jump_target.block_id), "quiet")
            : null)))));
  }

  return {
    normalizeErrors,
    renderErrors,
    statusBadges,
    renderStrip,
    renderImportForm,
    forwardJump,
    inverseJump,
    renderEvidenceJumps,
  };
})();
if (typeof globalThis !== "undefined") globalThis.NotebookPaperPrism = NotebookPaperPrism;
