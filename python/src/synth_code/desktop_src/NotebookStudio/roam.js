Studio.register('roam', async function render(ui) {
  const {root,state,project,call,h,button,row,card,status,detail,refresh,choose,changed} = ui;
  if (!project) {
    root.append(status("No project"));
    return;
  }
  const preview = state.preview;
  const receipt = state.receipt;
  const selected = state.path;
  const badge = (text, tone = "") => h("span", {class: "roam-badge" + (tone ? " " + tone : "")}, text);
  const statTile = (value, label, tone = "") =>
    h("div", {class: "roam-stat" + (tone ? " " + tone : "")},
      h("strong", {class: "roam-stat-val"}, value),
      h("span", {class: "roam-stat-label"}, label));

  async function selectArchive() {
    const path = await choose('open-file');
    if (!path) return;
    state.path = path;
    state.preview = null;
    state.canceled = false;
    await refresh();
  }
  async function previewArchive() {
    state.preview = await call("roam/preview", {path: state.path});
    state.canceled = false;
    await refresh();
  }
  root.append(card("Roam import",
    row(button(selected ? "Choose another JSON…" : "Choose JSON…", selectArchive),
      selected && button("Preview", previewArchive, "primary"),
      button(state.showPassiveInput ? "Hide passive input" : "Preview import", async () => {
        state.showPassiveInput = !state.showPassiveInput;
        await refresh();
      }, "quiet")),
    selected && h("div", {class:"mono small roam-path", title:selected}, selected.split("/").pop()),
    state.showPassiveInput && h("div", {class:"stack roam-passive-box"},
      h("input", {
        value: state.passivePath || "",
        placeholder: "Path",
        "aria-label": "Relative Roam export path",
        oninput: ev => { state.passivePath = ev.target.value; },
      }),
      h("textarea", {
        value: state.passivePayload || "",
        placeholder: "JSON or EDN",
        "aria-label": "Roam JSON or EDN payload",
        oninput: ev => { state.passivePayload = ev.target.value; },
      }),
      row(
        button("Run preview", async () => {
          const rel = (state.passivePath || "").trim();
          const params = rel ? {path: rel} : {payload: state.passivePayload || ""};
          state.passivePreview = await call("roam/import_preview", params);
          await refresh();
        }, "primary"),
        state.passivePreview && button("Clear", async () => {
          state.passivePreview = null;
          await refresh();
        }, "quiet")
      )
    )
  ));
  if (state.passivePreview) {
    const pp = state.passivePreview;
    const collisions = Array.isArray(pp.colliding_pages) ? pp.colliding_pages : [];
    const num = v => Number.isInteger(v) ? String(v) : "—";
    root.append(card("Preview import",
      row(
        badge(pp.zero_execution ? "Read-only" : "Unverified", pp.zero_execution ? "good" : "warn"),
        pp.format && badge(String(pp.format).toUpperCase()),
        pp.truncated && badge("Truncated", "warn")
      ),
      h("div", {class: "roam-metrics-grid"},
        statTile(num(pp.pages_count), " pages"),
        statTile(num(pp.blocks_count), " blocks"),
        statTile(num(pp.daily_notes_count), " daily notes"),
        statTile(num(pp.page_refs_count), " page refs"),
        statTile(num(pp.block_refs_count), " block refs"),
        statTile(String(collisions.length), " collisions", collisions.length > 0 ? "warn" : "")
      ),
      collisions.length > 0 && h("div", {class: "roam-collisions"},
        h("div", {class: "roam-subhead"}, "Conflicts"),
        h("div", {class: "list"}, ...collisions.map(c =>
          h("div", {class: "item roam-collision-row"}, row(
            h("span", {class: "grow roam-page-title"}, c.title),
            status(String(c.reason || "").replaceAll("_", " "), "warn")
          ))))),
      pp.preview_digest && detail("Details", {"Preview SHA-256": pp.preview_digest})
    ));
  }
  if (preview) {
    const stale = preview.revision !== project.revision;
    const blocked = !preview.can_import || stale || state.canceled;
    const imported = receipt && receipt.preview_id === preview.preview_id;
    const stateText = state.canceled ? "Canceled" : imported ? (receipt.state === "undone" ? "Reverted" : "Imported") :
      stale ? "Project changed" : preview.can_import ? "Ready to import" : "Conflicts";
    const stateTone = imported && receipt.state !== "undone" ? "good" : blocked ? "warn" : "good";
    const hasDuplicateTitles = Array.isArray(preview.duplicate_page_titles);
    const duplicateTitles = hasDuplicateTitles ? preview.duplicate_page_titles : [];
    const duplicateTitleCount = hasDuplicateTitles ? duplicateTitles.length : null;
    const countText = value => Number.isInteger(value) ? String(value) : "—";
    const warnTone = value => Number.isInteger(value) && value > 0 ? "warn" : "";
    const metricRow = (label, value, tone = "") =>
      h("tr", {}, h("th", {}, label), h("td", {class: tone}, countText(value)));
    const summaryTable = h("div", {class: "roam-summary-wrap"},
      h("table", {"aria-label": "Import summary"},
        h("tbody", {},
          metricRow("Pages", preview.page_count),
          metricRow("Blocks", preview.block_count),
          metricRow("Page refs", preview.page_ref_count),
          metricRow("Block refs", preview.block_ref_count),
          metricRow("Unresolved refs", preview.unresolved_ref_count, warnTone(preview.unresolved_ref_count)),
          metricRow("Duplicate titles", duplicateTitleCount, warnTone(duplicateTitleCount)),
          metricRow("Unsupported syntax", preview.unsupported_syntax_count, warnTone(preview.unsupported_syntax_count)))));
    root.append(card("Preview",
      row(
        badge(stateText, stateTone),
        preview.conflicting_pages > 0 && badge(preview.conflicting_pages + " conflicts", "bad"),
        preview.duplicate_uids > 0 && badge(preview.duplicate_uids + " duplicate UIDs", "bad")
      ),
      h("div", {class: "roam-metrics-grid"},
        statTile(String(preview.new_pages), " new pages", preview.new_pages > 0 ? "good" : ""),
        statTile(String(preview.unchanged_pages), " unchanged"),
        statTile(String(preview.new_blocks), " new blocks", preview.new_blocks > 0 ? "good" : ""),
        statTile(String(preview.unchanged_blocks), " unchanged blocks")
      ),
      summaryTable,
      !imported && !state.canceled && row(
        h("button",{class:"primary",disabled:blocked,onclick:async()=>{
          const result = await call("roam/import", {preview_id:preview.preview_id});
          state.receipt = {...result, preview_id:preview.preview_id};
          await changed();
        }}, "Import"),
        button("Cancel", async()=>{
          await call("roam/cancel", {preview_id:preview.preview_id});
          state.canceled = true;
          await refresh();
        }, "quiet")),
      duplicateTitles.length > 0 && detail(
        duplicateTitles.length + " duplicate page titles",
        duplicateTitles.join("\n")),
      h("div", {class: "roam-page-section"},
        h("div", {class: "roam-subhead"}, "Pages"),
        h("div", {class: "list roam-page-list"}, ...preview.pages.map(page =>
          h("div", {class: "item roam-page-row roam-page-" + (page.status || "unchanged")}, row(
            h("span", {class: "grow roam-page-title"}, page.title),
            page.title_collision && h("span", {class: "pill warn"}, "Duplicate title"),
            status(page.status === "conflicting" ? "Conflict" : page.status,
              page.status === "conflicting" ? "bad" : page.status === "new" ? "good" : ""),
            status(page.blocks + " blocks")))))),
      preview.unsupported_or_missing_count > 0 && detail(
        preview.unsupported_or_missing_count + " source warnings",
        preview.warnings.map(w => w.kind.replaceAll("_"," ") + " · " + w.uid + " · " + w.detail).join("\n"))
    ));
  }
  if (receipt) {
    const undone = receipt.state === "undone";
    const available = !undone && receipt.revision === project.revision;
    root.append(card("Last import",
      h("div", {class: "roam-receipt-box"},
        row(
          badge(undone ? "Reverted" : "Imported", "good"),
          status((receipt.new_pages || 0) + " pages"),
          status((receipt.new_blocks || 0) + " blocks")
        ),
        row(
          h("button", {disabled:!available,class:"quiet",onclick:async()=>{
            const result = await call("roam/undo", {preview_id:receipt.preview_id});
            state.receipt = {...receipt,...result};
            await changed();
          }}, "Undo import"),
          !undone && !available && status("Project has newer edits", "warn")
        ))
    ));
  }
});
