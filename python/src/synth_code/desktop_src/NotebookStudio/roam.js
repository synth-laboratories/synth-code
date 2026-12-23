Studio.register('roam', async function render(ui) {
  const {root,state,project,call,h,button,row,card,status,detail,refresh,choose,changed} = ui;
  if (!project) {
    root.append(status("No project"));
    return;
  }
  const preview = state.preview;
  const receipt = state.receipt;
  const selected = state.path;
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
    selected && h("div", {class:"mono small", title:selected}, selected.split("/").pop()),
    state.showPassiveInput && h("div", {class:"stack"},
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
        status(pp.zero_execution ? "Read-only" : "Unverified", pp.zero_execution ? "good" : "warn"),
        pp.format && status(String(pp.format).toUpperCase()),
        pp.truncated && status("Truncated", "warn")
      ),
      row(
        status(num(pp.pages_count) + " pages"),
        status(num(pp.blocks_count) + " blocks"),
        status(num(pp.daily_notes_count) + " daily notes"),
        status(num(pp.page_refs_count) + " page refs"),
        status(num(pp.block_refs_count) + " block refs"),
        status(collisions.length + " collisions", collisions.length > 0 ? "warn" : "")
      ),
      collisions.length > 0 && h("div", {class:"list"}, ...collisions.map(c =>
        h("div", {class:"item"}, row(
          h("span", {class:"grow"}, c.title),
          status(String(c.reason || "").replaceAll("_", " "), "warn")
        )))),
      pp.preview_digest && detail("Details", {"Preview SHA-256": pp.preview_digest})
    ));
  }
  if (preview) {
    const stale = preview.revision !== project.revision;
    const blocked = !preview.can_import || stale || state.canceled;
    const imported = receipt && receipt.preview_id === preview.preview_id;
    const stateText = state.canceled ? "Canceled" : imported ? (receipt.state === "undone" ? "Reverted" : "Imported") :
      stale ? "Project changed" : preview.can_import ? "Ready to import" : "Conflicts";
    const hasDuplicateTitles = Array.isArray(preview.duplicate_page_titles);
    const duplicateTitles = hasDuplicateTitles ? preview.duplicate_page_titles : [];
    const duplicateTitleCount = hasDuplicateTitles ? duplicateTitles.length : null;
    const countText = value => Number.isInteger(value) ? String(value) : "—";
    const warnTone = value => Number.isInteger(value) && value > 0 ? "warn" : "";
    const metricRow = (label, value, tone = "") =>
      h("tr", {}, h("th", {}, label), h("td", {class: tone}, countText(value)));
    const summaryTable = h("table", {"aria-label": "Import summary"},
      h("tbody", {},
        metricRow("Pages", preview.page_count),
        metricRow("Blocks", preview.block_count),
        metricRow("Page refs", preview.page_ref_count),
        metricRow("Block refs", preview.block_ref_count),
        metricRow("Unresolved refs", preview.unresolved_ref_count, warnTone(preview.unresolved_ref_count)),
        metricRow("Duplicate titles", duplicateTitleCount, warnTone(duplicateTitleCount)),
        metricRow("Unsupported syntax", preview.unsupported_syntax_count, warnTone(preview.unsupported_syntax_count))));
    root.append(card("Preview",
      row(status(stateText, imported && receipt.state !== "undone" ? "good" : blocked ? "warn" : "good"),
        status(preview.new_pages + " new pages"),
        status(preview.unchanged_pages + " unchanged"),
        preview.conflicting_pages > 0 && status(preview.conflicting_pages + " conflicts", "bad")),
      row(status(preview.new_blocks + " new blocks"),
        status(preview.unchanged_blocks + " unchanged blocks"),
        preview.duplicate_uids > 0 && status(preview.duplicate_uids + " duplicate UIDs", "bad")),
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
      h("div",{class:"list"}, ...preview.pages.map(page =>
        h("div",{class:"item"},row(h("span",{class:"grow"},page.title),
          page.title_collision && h("span",{class:"pill warn"},"Duplicate title"),
          status(page.status === "conflicting" ? "Conflict" : page.status,
            page.status === "conflicting" ? "bad" : page.status === "new" ? "good" : ""),
          status(page.blocks + " blocks"))))),
      preview.unsupported_or_missing_count > 0 && detail(
        preview.unsupported_or_missing_count + " source warnings",
        preview.warnings.map(w => w.kind.replaceAll("_"," ") + " · " + w.uid + " · " + w.detail).join("\n"))
    ));
  }
  if (receipt) {
    const undone = receipt.state === "undone";
    const available = !undone && receipt.revision === project.revision;
    root.append(card("Last import",
      row(status(undone ? "Reverted" : "Imported", "good"),
        status((receipt.new_pages || 0) + " pages"),status((receipt.new_blocks || 0) + " blocks")),
      h("button", {disabled:!available,class:"quiet",onclick:async()=>{
        const result = await call("roam/undo", {preview_id:receipt.preview_id});
        state.receipt = {...receipt,...result};
        await changed();
      }}, "Undo import"),
      !undone && !available && status("Project has newer edits", "warn")
    ));
  }
  const history = state.history;
  const revisions = Array.isArray(history?.revisions) ? history.revisions : [];
  const pages = Array.isArray(project.pages) ? project.pages : [];
  if (pages.length && (!state.historyPageId || !pages.some(p => p.id === state.historyPageId))) {
    state.historyPageId = pages[0].id;
  }
  if (revisions.length) {
    if (!state.fromRevision || !revisions.some(r => r.revision === state.fromRevision)) {
      state.fromRevision = revisions[0].revision;
    }
    if (!state.toRevision || !revisions.some(r => r.revision === state.toRevision)) {
      state.toRevision = revisions[revisions.length - 1].revision;
    }
  }
  const makeSelect = (label, options, value, onChange) => h("select", {
    "aria-label": label,
    onchange: ev => onChange(ev.target.value),
  }, ...options.map(([k, text]) => h("option", {value: k, selected: k === value}, text)));

  const diff = state.historyDiff;
  const restore = state.restorePreview;
  root.append(card("History",
    row(
      button(history ? "Refresh history" : "Load history", async () => {
        state.history = await call("roam/history_list", {limit: 50});
        state.historyDiff = null;
        state.restorePreview = null;
        await refresh();
      }, "quiet"),
      history && status(revisions.length + (revisions.length === 1 ? " snapshot" : " snapshots")),
      history?.truncated && status("Truncated", "warn")
    ),
    revisions.length > 0 && pages.length > 0 && row(
      makeSelect("Page", pages.map(p => [p.id, p.title]), state.historyPageId, v => {
        state.historyPageId = v;
      }),
      makeSelect("From revision", revisions.map(r => [r.revision, r.revision.slice(0, 8) + " · " + r.summary]),
        state.fromRevision, v => { state.fromRevision = v; }),
      makeSelect("To revision", revisions.map(r => [r.revision, r.revision.slice(0, 8) + " · " + r.summary]),
        state.toRevision, v => { state.toRevision = v; })
    ),
    revisions.length > 0 && pages.length > 0 && row(
      button("Diff", async () => {
        state.historyDiff = await call("roam/history_diff", {
          page_id: state.historyPageId,
          from_revision: state.fromRevision,
          to_revision: state.toRevision,
        });
        await refresh();
      }, "primary"),
      button("Restore preview", async () => {
        state.restorePreview = await call("roam/history_restore_preview", {
          page_id: state.historyPageId,
          target_revision: state.fromRevision,
          expected_current_revision: project.revision,
        });
        await refresh();
      }, "quiet")
    ),
    diff && h("div", {class:"stack"},
      row(
        status("+" + diff.added.length + " added", diff.added.length > 0 ? "good" : ""),
        status("−" + diff.removed.length + " removed", diff.removed.length > 0 ? "bad" : ""),
        status("~" + diff.modified.length + " modified", diff.modified.length > 0 ? "warn" : ""),
        status(diff.unchanged_count + " unchanged")
      ),
      h("div", {class:"list"},
        ...diff.added.map(b => h("div", {class:"item"}, row(status("+", "good"), h("span", {class:"grow small"}, b.text)))),
        ...diff.removed.map(b => h("div", {class:"item"}, row(status("−", "bad"), h("span", {class:"grow small"}, b.text)))),
        ...diff.modified.map(b => h("div", {class:"item"}, h("div", {class:"stack"},
          row(status("−", "bad"), h("span", {class:"small muted"}, b.before)),
          row(status("+", "good"), h("span", {class:"small"}, b.after))
        )))
      )
    ),
    restore && h("div", {class:"stack"},
      row(
        status("Restore preview", "good"),
        status(restore.would_overwrite_blocks + " blocks overwritten", restore.would_overwrite_blocks > 0 ? "warn" : "")
      ),
      detail("Details", {"Restore SHA-256": restore.approval_digest})
    ),
    revisions.length > 0 && h("div", {class:"list"}, ...revisions.slice().reverse().slice(0, 12).map(r =>
      h("div", {class:"item"}, row(
        h("span", {class:"grow small"}, r.summary),
        r.is_current && status("Current", "good"),
        status(r.page_count + "p · " + r.block_count + "b")
      )))),
    revisions.length > 0 && detail("Details", {Revisions: revisions.slice().reverse().slice(0, 12).map(r => ({summary: r.summary, revision: r.revision}))})
  ));
});
