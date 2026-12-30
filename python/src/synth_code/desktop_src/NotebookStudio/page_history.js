const HISTORY_CHANGES = {
  page_added: "Page added", renamed: "Renamed", lines_added: "Lines added", lines_removed: "Lines removed",
  lines_moved: "Lines moved", edited: "Edited", other_page: "Other page",
};
const HISTORY_BLOCKED = {
  page_deleted: () => "Page deleted",
  lines_on_another_page: count => `${historyCount(count, "line")} now on another page`,
  lines_from_another_page: count => `${historyCount(count, "line")} from another page`,
  the_day_has_another_page: () => "This day has another page",
};
function historyCount(count, word) { return `${count} ${word}${count === 1 ? "" : "s"}`; }

Studio.register('history', async function render(ui) {
  const {root,state,project,selection,call,h,button,row,card,status,detail,refresh,changed,notice} = ui;
  if (!project) {
    root.append(status("No project"));
    return;
  }
  const pages = Array.isArray(project.pages) ? project.pages : [];
  // Opened from a page, it shows that page.
  if (ui.entering && pages.some(p => p.id === selection?.pageID)) state.pageID = selection.pageID;
  if (!pages.some(p => p.id === state.pageID)) state.pageID = pages[0]?.id;
  // An answer about another page or revision goes.
  if (state.about !== state.pageID + project.revision) {
    Object.assign(state, {about: state.pageID + project.revision, history: null, diff: null, restore: null});
  }
  if (!state.history && state.pageID) state.history = await call("roam/history_list", {limit: 50, page_id: state.pageID});
  const {history, diff, restore} = state;
  const revisions = Array.isArray(history?.revisions) ? history.revisions : [];
  if (revisions.length) {
    if (!revisions.some(r => r.revision === state.from)) state.from = revisions[0].revision;
    if (!revisions.some(r => r.revision === state.to)) state.to = revisions[revisions.length - 1].revision;
  }
  const choice = (label, options, value, onChange) => {
    const control = ui.select(options, value, onChange);
    control.setAttribute("aria-label", label);
    return control;
  };
  const named = r => [r.made_at ? new Date(r.made_at).toLocaleString() : r.revision.slice(0, 8) + " · Date unknown",
    HISTORY_CHANGES[r.change]].filter(Boolean).join(" · ");
  const versions = revisions.map(r => [r.revision, named(r)]);
  const target = restore && revisions.find(r => r.revision === restore.target_revision);
  const difference = found => h("div", {class:"stack"},
    row(
      status("+" + found.added.length + " added", found.added.length > 0 ? "good" : ""),
      status("−" + found.removed.length + " removed", found.removed.length > 0 ? "bad" : ""),
      status("~" + found.modified.length + " modified", found.modified.length > 0 ? "warn" : ""),
      status(found.unchanged_count + " unchanged")
    ),
    h("div", {class:"list"},
      ...found.added.map(b => h("div", {class:"item"}, row(status("+", "good"), h("span", {class:"grow small"}, b.text)))),
      ...found.removed.map(b => h("div", {class:"item"}, row(status("−", "bad"), h("span", {class:"grow small"}, b.text)))),
      ...found.modified.map(b => h("div", {class:"item"}, h("div", {class:"stack"},
        row(status("−", "bad"), h("span", {class:"small muted"}, b.before)),
        row(status("+", "good"), h("span", {class:"small"}, b.after))
      )))
    ));

  root.append(card("Version history",
    row(
      pages.length > 0 && choice("Page", pages.map(p => [p.id, p.title]), state.pageID, async id => {
        state.pageID = id;
        await refresh();
      }),
      button("Refresh history", async () => {
        state.history = null;
        await refresh();
      }, "quiet"),
      status(revisions.length + (revisions.length === 1 ? " snapshot" : " snapshots")),
      history?.truncated && status("Truncated", "warn")
    ),
    revisions.length > 0 && row(
      choice("From revision", versions, state.from, async id => {
        state.from = id;
        state.restore = null;
        await refresh();
      }),
      choice("To revision", versions, state.to, id => { state.to = id; })
    ),
    revisions.length > 0 && row(
      button("Diff", async () => {
        state.diff = await call("roam/history_diff", {
          page_id: state.pageID,
          from_revision: state.from,
          to_revision: state.to,
        });
        await refresh();
      }, "primary"),
      button("Restore preview", async () => {
        state.restore = await call("roam/history_restore_preview", {
          page_id: state.pageID,
          target_revision: state.from,
          expected_current_revision: project.revision,
        });
        await refresh();
      }, "quiet")
    ),
    diff && difference(diff),
    restore && h("div", {class:"stack"},
      row(
        status("Restore preview", "good"),
        target && status(named(target)),
        status(restore.would_overwrite_blocks + " blocks overwritten", restore.would_overwrite_blocks > 0 ? "warn" : ""),
        !restore.has_changes && status("Same as now"),
        restore.diff.title_changed && status("Name · " + restore.page_title),
        restore.order_changed && status("Order changed"),
        restore.links_lost > 0 && status(historyCount(restore.links_lost, "link") + " to removed lines", "warn"),
        restore.lines_unshared > 0 && status(historyCount(restore.lines_unshared, "line") + " no longer shared", "warn"),
        ...restore.blocked.map(item => status(HISTORY_BLOCKED[item.reason](item.count), "bad"))
      ),
      difference(restore.diff),
      restore.has_changes && restore.blocked.length === 0 && row(button("Restore", async () => {
        await call("roam/history_restore", {
          page_id: restore.page_id,
          target_revision: restore.target_revision,
          expected_current_revision: restore.current_revision,
          approval_digest: restore.approval_digest,
        });
        notice("Restored", "good");
        await changed();
      }, "primary")),
      detail("Details", {"Restore SHA-256": restore.approval_digest})
    ),
    revisions.length > 0 && h("div", {class:"list"}, ...revisions.slice().reverse().slice(0, 12).map(r =>
      h("div", {class:"item"}, row(
        h("span", {class:"grow small", title: r.summary}, named(r)),
        r.is_current && status("Current", "good"),
        status(r.page_count + "p · " + r.block_count + "b")
      )))),
    revisions.length > 0 && detail("Details", {Revisions: revisions.slice().reverse().slice(0, 12).map(r => ({summary: r.summary, revision: r.revision}))})
  ));
});
