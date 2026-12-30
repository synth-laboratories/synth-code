(() => {
  const labels = {
    pending: "Needs review",
    applying: "Application interrupted",
    undoing: "Undo interrupted",
    accepted: "Accepted",
    partially_accepted: "Partially accepted",
    rejected: "Rejected",
    undone: "Undone",
  };

  const conflictLabels = {
    concurrent_edit: "Concurrent edit",
    already_applied: "Already applied",
    target_deleted: "Target deleted",
  };

  const tone = (state) => {
    if (state === "accepted" || state === "clean" || state === "already_applied") return "good";
    if (state === "applying" || state === "undoing" || state === "target_deleted") return "bad";
    if (state === "pending" || state === "partially_accepted" || state === "concurrent_edit") return "warn";
    return "";
  };

  const refusalLabel = (code, fallback = "") => {
    if (code === "review_undo_concurrent_edit_refused") return "Undo refused · concurrent edit";
    if (code === "review_target_changed") return "Target changed";
    if (code === "review_grant_refused") return "Grant refused";
    return fallback || String(code || "Action refused").replaceAll("_", " ");
  };

  const textOf = (value) => {
    if (!value) return "";
    if (typeof value.text === "string") return value.text;
    return value.block?.text ?? "";
  };

  const short = (value) => (typeof value === "string" ? value.slice(0, 12) : "");

  function renderWordDiff(h, spans, fallbackText, insClass, delClass) {
    if (!Array.isArray(spans) || !spans.length) {
      return h("pre", {class: "code threeway-pre"}, fallbackText ?? "");
    }
    const nodes = [];
    for (const span of spans) {
      if (span.op === "equal") {
        if (span.after) nodes.push(span.after);
      } else if (span.op === "insert") {
        if (span.after) nodes.push(h("ins", {class: insClass}, span.after));
      } else if (span.op === "delete") {
        if (span.before) nodes.push(h("del", {class: delClass}, span.before));
      } else if (span.op === "replace") {
        if (span.before) nodes.push(h("del", {class: delClass}, span.before));
        if (span.after) nodes.push(h("ins", {class: insClass}, span.after));
      }
    }
    return h("pre", {class: "code threeway-pre"}, ...nodes);
  }

  function inlineDiff(h, before, after) {
    if (before === after) return h("pre", {class: "code"}, before);
    const oldLines = before.split("\n");
    const newLines = after.split("\n");
    let first = 0;
    while (first < oldLines.length && first < newLines.length && oldLines[first] === newLines[first]) first++;
    let tail = 0;
    while (
      tail < oldLines.length - first &&
      tail < newLines.length - first &&
      oldLines[oldLines.length - 1 - tail] === newLines[newLines.length - 1 - tail]
    ) tail++;
    const context = oldLines.slice(Math.max(0, first - 3), first);
    const ending = tail ? oldLines.slice(oldLines.length - tail, oldLines.length - tail + 3) : [];
    return h("div", {class: "stack"},
      first > 3 ? h("div", {class: "muted small"}, `… ${first - 3} unchanged lines`) : null,
      context.length ? h("pre", {class: "code muted"}, context.map(line => `  ${line}`).join("\n")) : null,
      h("div", {class: "stack"},
        h("span", {class: "small muted"}, "− Original"),
        h("pre", {class: "code"}, oldLines.slice(first, oldLines.length - tail).map(line => `− ${line}`).join("\n")),
        h("span", {class: "small muted"}, "+ Proposed"),
        h("pre", {class: "code"}, newLines.slice(first, newLines.length - tail).map(line => `+ ${line}`).join("\n"))
      ),
      ending.length ? h("pre", {class: "code muted"}, ending.map(line => `  ${line}`).join("\n")) : null,
      tail > ending.length ? h("div", {class: "muted small"}, `… ${tail - ending.length} unchanged lines`) : null
    );
  }

  function renderThreeWayGrid(h, status, hunk) {
    const isConcurrent = hunk.conflict_status === "concurrent_edit";
    const isDeleted = hunk.conflict_status === "target_deleted";
    const currentBody = isDeleted
      ? status("Target deleted", "bad")
      : isConcurrent
        ? renderWordDiff(h, hunk.diff_original_to_current?.words, hunk.current, "tw-human-ins", "tw-human-del")
        : h("pre", {class: "code threeway-pre"}, hunk.current ?? "");
    const proposedBody = renderWordDiff(
      h, hunk.diff_original_to_proposed?.words, hunk.proposed, "tw-agent-ins", "tw-agent-del"
    );
    return h("div", {class: "threeway-grid", role: "table", "aria-label": "Three-way comparison"},
      h("div", {class: "threeway-col", role: "cell"},
        h("div", {class: "threeway-head"}, h("span", {class: "small muted"}, "Original")),
        h("pre", {class: "code threeway-pre"}, hunk.original ?? "")),
      h("div", {class: "threeway-col" + (isConcurrent ? " concurrent" : isDeleted ? " deleted" : ""), role: "cell"},
        h("div", {class: "threeway-head"},
          h("span", {class: "small muted"}, "Current"),
          isConcurrent ? status("Concurrent edit", "warn") : null),
        currentBody),
      h("div", {class: "threeway-col proposed", role: "cell"},
        h("div", {class: "threeway-head"}, h("span", {class: "small muted"}, "Proposed")),
        proposedBody)
    );
  }

  const structured = {view: "View", widget: "Tool"};
  // An agent is called what the program calls it, or by its ID. What it calls itself stands under Provenance.
  const nameOf = ({author, agent_id, agent_name}) => agent_id ? agent_name || agent_id : author;
  // The program writes the author of a run it knows, and the ID of an agent that gave no name.
  const authorOf = ({author, agent_id, agent_name}) => !agent_id || agent_name !== agent_id ? {author}
    : author === agent_id ? {} : {author_given_by_agent: author};

  // A view or tool as its block holds it. The block's text is its title.
  function definitionOf(kind, block) {
    const held = NotebookMath.metadata(block)[kind];
    return held ? {...held, title: block.text} : null;
  }

  // What a view would show on its page, read as every view is. A choice in it changes only this picture.
  async function drawView(ui, key, label, view) {
    const {h, call, row, status, state, refresh} = ui, values = (state.seen ??= {})[key] ??= {};
    let shown;
    try { shown = await call("views/preview", {view, values}); }
    catch (error) { return unseen(ui, label, view, error); }
    const none = shown.blocks.some(block => block.source && block.matched === 0);
    return h("section", {class: "card", "data-seen": key}, h("span", {class: "small muted"}, label),
      h("h3", {}, view.title), row(NotebookViews.badges(ui, shown)),
      h("div", {class: "stack"}, NotebookViews.controls(ui, shown, (id, value) => { values[id] = value; return refresh(); })),
      ...NotebookViews.draw(ui, shown, NotebookViews.blank), none ? status("No rows match", "warn") : null);
  }

  // Why nothing is drawn. It must never look like a view without rows.
  function unseen(ui, label, definition, error) {
    const {h, status} = ui;
    return h("section", {class: "card", "data-unseen": error.code}, h("span", {class: "small muted"}, label),
      h("h3", {}, definition.title), status("Cannot be shown · " + ui.reason(error.code || error.message), "bad"));
  }

  // A tool's rows, its reach, its keys and its size. Its script is only read here.
  async function drawTool(ui, key, label, widget, before) {
    const {h, call, row, status, state} = ui;
    let shown;
    try { shown = await call("widgets/preview", {widget}); }
    catch (error) { return unseen(ui, label, widget, error); }
    const looks = (state.seen ??= {})[key] ??= {}, panels = new Map(shown.widget.panels.map(panel => [panel.id, panel]));
    const lines = NotebookToolScript.lines(shown.widget.script).length;
    const keys = shown.keys.map(item => h("span", {class: "row"},
      h("span", {class: "kbd"}, NotebookToolScript.keyName(item.keys)), item.title || "No name"));
    if (shown.keys_unread) keys.push(status(`${shown.keys_unread} not readable`, "warn"));
    const old = shown.sources.filter(source => source.state !== "current")
      .map(source => status(`${source.from} · ${NotebookViews.stateText(source.state)}`, "warn"));
    return h("section", {class: "card", "data-seen": key}, h("span", {class: "small muted"}, label),
      h("h3", {}, shown.widget.title), row(status("Not running"), old),
      shown.panels.length ? null : status("Rows unavailable", "bad"),
      shown.panels.map(panel => NotebookToolPanels.draw(ui, panel, panels.get(panel.id), {act: null, send: null, open: looks[panel.id] ??= {}})),
      NotebookParts.facts(h, [["Keys", keys.length ? keys : "None"], ["Script", `${lines} line${lines === 1 ? "" : "s"}`]]),
      NotebookTools.abilities(ui, shown),
      h("details", {}, h("summary", {}, "Script"), NotebookToolScript.view(h, shown.widget.script,
        {before: before && before.script !== shown.widget.script ? before.script : null})));
  }

  // The proposed view or tool as it would stand on the page, before what it replaces.
  async function drawProposed(ui, key, edit) {
    const {h, status} = ui, draw = edit.kind === "view" ? drawView : drawTool;
    const old = edit.before.block ? definitionOf(edit.kind, edit.before.block) : null;
    const next = definitionOf(edit.kind, edit.after.block);
    return h("div", {class: "stack"},
      old ? status("Changes " + old.title, "warn") : null,
      await draw(ui, key + "/proposed", "Proposed", next, old),
      old ? await draw(ui, key + "/now", "Now", old, null) : null);
  }

  Studio.register("review", async function render(ui) {
    const {root, state, selection, project, call, h, button, field, input, select,
      row, card, status, detail, refresh, navigate, changed, uid} = ui;
    if (!project) {
      root.append(card("Review", status("No project selected")));
      return;
    }

    const results = await call("review/list");
    const all = Array.isArray(results.proposals) ? results.proposals : [];
    const scope = state.blockScope;
    const proposals = scope ? all.flatMap(proposal => {
      const groups = proposal.groups.filter(group =>
        group.affected_claims?.includes(scope.target_id) ||
        group.edits.some(edit => edit.kind === "block" && edit.target === scope.target_id));
      return groups.length ? [{...proposal, groups}] : [];
    }) : all;
    if (scope) {
      root.append(card("Selected block", h("blockquote", {}, NotebookQuote.shown(h, scope)),
        row(scope.revision !== project.revision ? status("Selection changed", "warn") : null,
          button("All proposals", () => { state.blockScope = null; return refresh(); }, "quiet"))));
    }
    const priority = p => p.groups.some(g => ["pending", "applying", "undoing"].includes(g.state)) ? 0 : 1;
    proposals.sort((left, right) => priority(left) - priority(right));
    const requested = state.proposal_id;
    let proposal = proposals.find(item => item.id === requested) || null;
    if (!scope && requested && !proposal) {
      try {
        proposal = await call("review/get", {proposal_id: requested});
      } catch (error) {
        root.append(status(error.message, "bad"));
      }
    }
    if (!proposal && proposals.length) proposal = proposals[0];

    if (state.promotion) {
      const promotion = state.promotion;
      const pages = project.pages || [];
      const selectedPage = pages.find(page => page.id === selection?.pageID);
      let target = pages.some(page => page.id === state.promotionPage)
        ? state.promotionPage : selectedPage?.id || pages[0]?.id || "";
      const source = typeof promotion.source === "string" ? promotion.source : "";
      const excerpt = typeof promotion.text === "string" ? promotion.text : "";
      const citations = (Array.isArray(promotion.citations) ? promotion.citations : [])
        .filter(c => typeof c === "string" && c.length > 0);
      if (source && !citations.includes(source)) citations.unshift(source);
      let author = typeof promotion.author === "string" && promotion.author.trim() ? promotion.author : "Researcher";
      let preview = excerpt;
      root.append(card("Promote to notebook",
        field("Page", select(pages.map(page => [page.id, page.title]), target, value => {
          target = value;
          state.promotionPage = value;
        })),
        field("Author", input(author, "Author", value => { author = value; })),
        field("Excerpt", input(preview, "", value => { preview = value; }, true)),
        NotebookParts.promotion.named(source) ? status(NotebookParts.promotion.named(source)) :
          source ? detail("Exact source", source) : status("Source unavailable", "bad"),
        citations.length ? detail("Citations", citations) : null,
        row(
          button("Create proposal", async () => {
            if (!target || !source || !preview.trim() || !author.trim()) {
              ui.notice("Missing page, author, excerpt or source");
              return;
            }
            const created = await call("review/propose", {
              author,
              groups: [{id: uid(), citations, edits: [{kind: "promote", target, source, after: preview}]}],
            });
            state.proposal_id = created.id;
            delete state.promotion;
            delete state.promotionPage;
            await refresh();
          }, "primary"),
          button("Cancel", async () => {
            delete state.promotion;
            delete state.promotionPage;
            await refresh();
          }, "quiet")
        )
      ));
    }

    const pending = proposals.reduce((sum, item) => sum + item.groups.filter(g =>
      ["pending", "applying", "undoing"].includes(g.state)).length, 0);
    const options = proposals.map(item => {
      const targets = item.groups.flatMap(group => group.edits.map(edit =>
        edit.kind === "file" ? edit.target : edit.kind === "promote"
          ? project.pages?.find(page => page.id === edit.target)?.title || "Promotion"
          : structured[edit.kind] ? edit.after.block.text : "Block"));
      const targetLabel = [...new Set(targets)].slice(0, 2).join(", ");
      const unresolved = item.groups.filter(g => ["pending", "applying", "undoing"].includes(g.state)).length;
      return [item.id, `${nameOf(item)} · ${targetLabel || short(item.id)}${unresolved ? ` · ${unresolved} pending` : ""}`];
    });
    root.append(card("Review",
      row(
        status(pending ? (pending === 1 ? "1 group needs review" : `${pending} groups need review`) :
          (scope ? "No pending edits for this block" : "Up to date"), pending ? "warn" : ""),
        button("Refresh", async () => { await refresh(); }, "quiet")
      ),
      options.length ? field("Proposal", select(options, proposal?.id || options[0][0], async value => {
        state.proposal_id = value;
        await refresh();
      })) : status("No proposals")
    ));
    if (!proposal) return;

    const proposalId = proposal.id;
    const errors = state.errors || (state.errors = {});
    const layouts = state.layouts || (state.layouts = {});
    const showStale = state.showStale || (state.showStale = {});

    let accepted = {items: []};
    if (proposal.groups.some(group => ["accepted", "partially_accepted"].includes(group.state))) {
      try {
        accepted = await call("agent/accepted_items", {proposal_id: proposalId});
      } catch (error) {
        errors[proposalId] = refusalLabel(error.code, error.message);
      }
      if (!ui.active()) return;
    }
    // An accepted view or tool: the way to it, and one press that lets its agent read it.
    const itemRow = item => row(
      button(item.kind === "view" ? "Open view" : "Open tool",
        () => ui.show(item.kind === "view" ? "views" : "widgets",
          item.kind === "view" ? {viewID: item.block_id, draft: null} : {toolID: item.block_id}), "primary"),
      accepted.run === null ? null : item.adds.length ? button("Share with this agent", async () => {
        try {
          accepted = await call("agent/share_item", {
            proposal_id: proposalId, block_id: item.block_id, adds: item.adds, revision: accepted.revision});
          delete errors[proposalId];
        } catch (error) {
          errors[proposalId] = refusalLabel(error.code, error.message);
        }
        await refresh();
      }) : status("Shared with this agent", "good"),
      accepted.run !== null && item.adds.length
        ? h("span", {class: "small muted"}, ["Adds " + item.title, ...item.files].join(" · ")) : null);

    let threeWayData = null;
    try {
      threeWayData = await call("review/three_way", {proposal_id: proposalId});
    } catch (error) {
      errors[proposalId] = refusalLabel(error.code, error.message);
    }

    root.append(card(nameOf(proposal),
      status(proposal.agent_id ? "Agent proposal" : "Owner proposal"),
      errors[proposalId] ? status(errors[proposalId], "bad") : null,
      detail("Provenance", {
        id: proposal.id, ...authorOf(proposal), base_revision: proposal.base_revision,
        agent_id: proposal.agent_id, grant_id: proposal.grant_id,
      })
    ));

    for (const group of proposal.groups) {
      const key = `${proposalId}/${group.id}`;
      const params = {proposal_id: proposalId, group_id: group.id};
      const layout = layouts[key] || "threeway";
      const twGroup = threeWayData?.groups?.find(g => g.group_id === group.id) || null;
      const edits = group.edits;
      const hunks = twGroup?.hunks || edits.map((edit, idx) => ({
        hunk_index: idx, hunk_id: `${group.id}:${idx}`, kind: edit.kind, target: edit.target,
        page_id: edit.after?.page, block_id: edit.after?.block?.id,
        original: textOf(edit.before), current: textOf(edit.before), proposed: textOf(edit.after),
        original_sha256: edit.before_sha256, proposed_sha256: edit.after_sha256,
        conflict_status: "clean", hunk_state: group.state === "accepted" ? "accepted" : group.state === "rejected" ? "rejected" : "pending",
        stale_retained: false, can_accept: group.state === "pending", can_reject: group.state === "pending",
        can_undo: group.state === "accepted", undo_blocked_reason: null,
        diff_original_to_current: {changed: false, lines: [], words: []},
        diff_original_to_proposed: {changed: true, lines: [], words: []},
      }));
      const staleCount = hunks.filter(item => item.stale_retained).length;
      const hasResolvedStale = hunks.some(item => item.stale_retained && item.hunk_state !== "pending");
      const staleVisible = showStale[key] ?? !hasResolvedStale;
      const visibleHunks = staleVisible ? hunks : hunks.filter(item => !item.stale_retained || item.hunk_state === "pending");

      async function runAction(action, payload = params) {
        // A decided proposal stays on screen, whatever else still waits.
        state.proposal_id = proposalId;
        try {
          await call(`review/${action}`, payload);
          delete errors[key];
          await changed();
        } catch (error) {
          errors[key] = refusalLabel(error.code, error.message);
          await changed();
        }
      }

      const pictures = new Map();
      for (const hunk of visibleHunks) {
        const edit = edits[hunk.hunk_index];
        if (structured[edit.kind] && hunk.hunk_state === "pending")
          pictures.set(hunk.hunk_index, await drawProposed(ui, `${key}/${hunk.hunk_index}`, edit));
      }
      if (!ui.active()) return;
      const layoutTabs = () => h("div", {class: "row tabs"}, [["threeway", "Three-way"], ["inline", "Inline"], ["side", "Side by side"]].map(
        ([id, label]) => button(label, async () => { layouts[key] = id; await refresh(); },
          layout === id ? "quiet selected" : "quiet")));
      const defined = edits.every(edit => structured[edit.kind]);

      const hunkCards = visibleHunks.map(hunk => {
        const edit = edits[hunk.hunk_index];
        const targetPage = hunk.page_id;
        const blockId = hunk.block_id;
        const page = project.pages?.find(candidate => candidate.id === targetPage);
        const targetTitle = hunk.kind === "file" ? hunk.target : hunk.kind === "promote"
          ? `Promote · ${page?.title || targetPage}` : `${structured[edit?.kind] || "Block"} · ${page?.title || short(targetPage)}`;
        const diffView = layout === "threeway"
          ? renderThreeWayGrid(h, status, hunk)
          : layout === "side"
            ? row(
                h("div", {class: "grow stack"}, h("span", {class: "small muted"}, "Original"), h("pre", {class: "code"}, hunk.original)),
                h("div", {class: "grow stack"}, h("span", {class: "small muted"}, "Proposed"), h("pre", {class: "code"}, hunk.proposed))
              )
            : inlineDiff(h, hunk.original, hunk.proposed);

        // One edit has one decision, below. Several edits can be decided one by one.
        const several = edits.length > 1;
        const hunkActions = [];
        if (several && hunk.can_accept) {
          hunkActions.push(button("Accept", () => runAction("resolve_hunks", {
            ...params, decisions: [{hunk_index: hunk.hunk_index, decision: "accept"}],
          }), "primary"));
        }
        if (several && hunk.can_reject) {
          hunkActions.push(button("Reject", () => runAction("resolve_hunks", {
            ...params, decisions: [{hunk_index: hunk.hunk_index, decision: "reject"}],
          }), "danger"));
        }
        if (several && hunk.hunk_state === "accepted") {
          if (hunk.can_undo) {
            hunkActions.push(button("Undo accepted", () => runAction("undo_accepted", {
              ...params, hunk_indexes: [hunk.hunk_index],
            }), "quiet"));
          } else {
            const refused = status(refusalLabel(hunk.undo_blocked_reason), "bad");
            refused.setAttribute("data-refusal", hunk.undo_blocked_reason || "review_undo_concurrent_edit_refused");
            hunkActions.push(refused);
          }
        }
        if (hunk.stale_retained) {
          hunkActions.push(status("Retained", "muted"));
        }

        return h("div", {class: "item stack threeway-hunk" + (hunk.stale_retained ? " stale-retained" : "")},
          row(
            h("strong", {}, targetTitle),
            several ? status(labels[hunk.hunk_state] || hunk.hunk_state, tone(hunk.hunk_state)) : null,
            hunk.conflict_status === "clean" ? null
              : status(conflictLabels[hunk.conflict_status] || hunk.conflict_status, tone(hunk.conflict_status)),
            h("span", {class: "grow"}),
            page && hunk.kind !== "file" ? button("Open page", async () => {
              await navigate(targetPage, hunk.kind === "promote" && hunk.hunk_state !== "accepted" ? null : blockId);
            }, "quiet") : null
          ),
          pictures.get(hunk.hunk_index) || null,
          hunk.claims?.length ? NotebookClaimChanges(ui, hunk.claims) : null,
          structured[edit?.kind] ? h("details", {open: !!(state.definitions ??= {})[key],
            ontoggle: event => { state.definitions[key] = event.currentTarget.open; }},
            h("summary", {}, "Details"), defined ? layoutTabs() : null, diffView) : diffView,
          NotebookParts.promotion.origin(ui, edit?.after?.block),
          hunkActions.length ? row(...hunkActions) : null,
          detail("Target revisions", {
            original: hunk.original_sha256, current: hunk.current_sha256, proposed: hunk.proposed_sha256,
            pre_accept: hunk.pre_accept_digest || null, post_accept: hunk.post_accept_digest || null,
            target: hunk.target, metadata: edit?.after?.block?.metadata || null,
          })
        );
      });

      const heading = edits.length === 1 ? "Proposed change" : `${edits.length} grouped hunks`;
      const pendingClean = hunks.filter(item => item.can_accept).length;
      const pendingTotal = hunks.filter(item => item.hunk_state === "pending").length;
      const undoableCount = hunks.filter(item => item.can_undo).length;
      const blockedUndo = hunks.find(item => item.undo_blocked_reason);

      const groupActions = [
        button("Compare current", async () => { delete errors[key]; await refresh(); }, "quiet"),
      ];
      if (staleCount > 0) {
        groupActions.push(button(
          staleVisible ? `Hide stale (${staleCount})` : `Retained stale (${staleCount})`,
          async () => { showStale[key] = !staleVisible; await refresh(); },
          staleVisible ? "quiet selected" : "quiet"
        ));
      }
      if (group.state === "pending" && pendingTotal > 0 && pendingClean === pendingTotal) {
        groupActions.push(
          button(edits.length === 1 ? "Accept change" : "Accept group", () => runAction("accept"), "primary")
        );
      }
      if (group.state === "pending" && pendingTotal > 0) {
        groupActions.push(
          button(edits.length === 1 ? "Reject change" : "Reject group", () => runAction("reject"), "danger")
        );
      }
      if (undoableCount > 0) {
        groupActions.push(button("Undo accepted", () => runAction("undo_accepted"), "quiet"));
      } else if (blockedUndo && group.state === "accepted") {
        const badge = status(refusalLabel(blockedUndo.undo_blocked_reason), "bad");
        badge.setAttribute("data-refusal", blockedUndo.undo_blocked_reason);
        groupActions.push(badge);
      }
      if (group.state === "applying" || group.state === "undoing") {
        groupActions.push(button("Recover", () => runAction("recover"), "primary"));
      }

      root.append(card(heading,
        row(
          status(labels[group.state] || group.state, tone(group.state)),
          defined ? null : layoutTabs()
        ),
        h("div", {class: "stack"}, hunkCards),
        group.citations?.length ? detail("Supporting citations", group.citations) : null,
        group.affected_claims?.length ? detail("Affected claims", group.affected_claims) : null,
        group.recovery_conflicts?.length ? detail("Recovery conflicts", group.recovery_conflicts) : null,
        errors[key] ? status(errors[key], "bad") : null,
        ...accepted.items.filter(item => edits.some(edit => edit.after?.block?.id === item.block_id)).map(itemRow),
        row(...groupActions),
        detail("Decision history", {
          history: group.history,
          accepted_revision: group.accepted_revision,
          undone_revision: group.undone_revision || null,
        })
      ));
    }
  });
})();
