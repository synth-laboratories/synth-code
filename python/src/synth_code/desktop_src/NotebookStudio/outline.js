"use strict";

// §13 P0-A power-user outline helpers and interactive Studio panel.
const NotebookOutline = (() => {
  const MAX_UNDO = 50;
  const DEFAULT_WINDOW_SIZE = 120;
  const WINDOW_THRESHOLD = 160;
  const BULLET_LINE_RE = /^\s*(?:[-*+•◦▪⁃]|\d{1,4}[.)])\s+\S/;
  const FENCE_LINE_RE = /^\s*(?:`{3,}|~{3,})/;

  function buildIndex(blocks) {
    const byId = new Map();
    const hasChildren = new Set();
    for (let i = 0; i < blocks.length; i += 1) {
      byId.set(blocks[i].id, i);
      if (i + 1 < blocks.length && Number(blocks[i + 1].depth || 0) > Number(blocks[i].depth || 0)) {
        hasChildren.add(blocks[i].id);
      }
    }
    return { byId, hasChildren };
  }

  function hiddenCount(blocks, id, indexMap) {
    const start = blockIndex(blocks, id, indexMap);
    return start < 0 ? 0 : Math.max(0, subtreeEnd(blocks, start) - start - 1);
  }

  function zoomTrail(blocks, zoomId, index) {
    if (!zoomId || !index?.byId?.has(zoomId)) return [];
    const trail = [];
    let pos = index.byId.get(zoomId);
    let needDepth = Number(blocks[pos].depth || 0);
    trail.push(blocks[pos]);
    for (let i = pos - 1; i >= 0 && needDepth > 0; i -= 1) {
      const d = Number(blocks[i].depth || 0);
      if (d < needDepth) { trail.push(blocks[i]); needDepth = d; }
    }
    return trail.reverse();
  }

  function zoomedBlocks(blocks, zoomId, indexMap) {
    if (!zoomId) return { items: blocks, baseDepth: 0 };
    const start = blockIndex(blocks, zoomId, indexMap);
    if (start < 0) return { items: blocks, baseDepth: 0 };
    const end = subtreeEnd(blocks, start);
    return { items: blocks.slice(start, end), baseDepth: Number(blocks[start].depth || 0) };
  }

  function blockIndex(blocks, id, indexMap) {
    if (indexMap) return indexMap.has(id) ? indexMap.get(id) : -1;
    return blocks.findIndex(item => item.id === id);
  }

  function subtreeEnd(blocks, index) {
    if (index < 0 || index >= blocks.length) return index;
    const baseDepth = Number(blocks[index].depth || 0);
    let end = index + 1;
    while (end < blocks.length && Number(blocks[end].depth || 0) > baseDepth) end += 1;
    return end;
  }

  function isDescendantOrSelf(blocks, sourceId, targetId, indexMap) {
    if (!sourceId || !targetId || sourceId === targetId) return true;
    const start = blockIndex(blocks, sourceId, indexMap);
    if (start < 0) return true;
    const target = blockIndex(blocks, targetId, indexMap);
    return target >= start && target < subtreeEnd(blocks, start);
  }

  function contiguousSelection(blocks, anchorId, focusId, indexMap) {
    const start = blockIndex(blocks, anchorId, indexMap);
    const end = blockIndex(blocks, focusId, indexMap);
    if (start < 0 && end < 0) return [];
    if (start < 0) return [blocks[end].id];
    if (end < 0) return [blocks[start].id];
    const out = [];
    for (let i = Math.min(start, end), hi = Math.max(start, end); i <= hi; i += 1) out.push(blocks[i].id);
    return out;
  }

  function stepSelection(blocks, anchorId, focusId, delta, indexMap) {
    if (!blocks.length) return { anchorId: null, focusId: null, selectedIds: [] };
    const anchor = anchorId || focusId || blocks[0].id;
    const current = blockIndex(blocks, focusId || anchor, indexMap);
    const nextIdx = Math.max(0, Math.min(blocks.length - 1, (current < 0 ? 0 : current) + (delta < 0 ? -1 : 1)));
    const nextFocus = blocks[nextIdx].id;
    return { anchorId: anchor, focusId: nextFocus, selectedIds: contiguousSelection(blocks, anchor, nextFocus, indexMap) };
  }

  // The HTML of a copied list has the levels that its plain text may not have. Its head says nothing of them.
  function copiedList(html) {
    if (typeof html !== "string" || !/<li[\s>]|mso-list:|MsoList/i.test(html)) return null;
    const body = html.slice(Math.max(0, html.search(/<body[\s>]/i)));
    return body.length < 512 * 1024 ? body : null;
  }

  function shouldUseStructuredPaste(rawText) {
    if (typeof rawText !== "string") return false;
    const lines = rawText.replace(/\r\n?/g, "\n").replace(/\x00/g, "").split("\n");
    let nonEmpty = 0;
    let first = "";
    for (let i = 0; i < lines.length; i += 1) {
      if (!lines[i].trim()) continue;
      nonEmpty += 1;
      if (nonEmpty === 1) first = lines[i];
      if (nonEmpty >= 2) return true;
    }
    return nonEmpty === 1 && (BULLET_LINE_RE.test(first) || FENCE_LINE_RE.test(first));
  }

  function visibleOutlineBlocks(blocks, collapsedIds) {
    if (!collapsedIds || !collapsedIds.size) return blocks.slice();
    const out = [];
    let hiddenBelow = null;
    for (let i = 0; i < blocks.length; i += 1) {
      const blk = blocks[i];
      const depth = Number(blk.depth || 0);
      if (hiddenBelow !== null && depth > hiddenBelow) continue;
      hiddenBelow = collapsedIds.has(blk.id) ? depth : null;
      out.push(blk);
    }
    return out;
  }

  function filterBlocks(blocks, query, collapsedIds) {
    const needle = typeof query === "string" ? query.trim().toLowerCase() : "";
    if (!needle) return visibleOutlineBlocks(blocks, collapsedIds);
    const keep = new Uint8Array(blocks.length);
    const ancestors = [];
    for (let i = 0; i < blocks.length; i += 1) {
      const depth = Number(blocks[i].depth || 0);
      ancestors.length = depth;
      ancestors[depth] = i;
      if (String(blocks[i].display_text || blocks[i].text || "").toLowerCase().includes(needle)) {
        for (let k = 0; k <= depth; k += 1) if (ancestors[k] !== undefined) keep[ancestors[k]] = 1;
      }
    }
    const out = [];
    for (let i = 0; i < blocks.length; i += 1) if (keep[i]) out.push(blocks[i]);
    return out;
  }

  function sliceWindow(items, offset, windowSize = DEFAULT_WINDOW_SIZE) {
    const size = Math.max(1, Math.floor(windowSize || DEFAULT_WINDOW_SIZE));
    const total = items.length;
    if (total <= Math.max(size, WINDOW_THRESHOLD)) {
      return { start: 0, end: total, total, windowed: false, items };
    }
    const start = Math.max(0, Math.min(Math.floor(offset || 0), total - size));
    const end = Math.min(total, start + size);
    return { start, end, total, windowed: true, items: items.slice(start, end) };
  }

  function renderBlockFragment(doc, blocks, opts) {
    const {
      h, activeId, selectedIds, hasChildren, collapsedIds, countHidden, baseDepth = 0,
      onCreateRow, renderActive, onToggleCollapse, onZoom, renderAfterRow,
      renderText = text => [text], renderKind = () => null,
    } = opts;
    const win = sliceWindow(blocks, opts.offset || 0, opts.windowSize || DEFAULT_WINDOW_SIZE);
    const fragment = doc.createDocumentFragment();
    const multi = selectedIds && selectedIds.size > 1;
    for (let i = 0; i < win.items.length; i += 1) {
      const block = win.items[i];
      const isMulti = Boolean(multi && selectedIds.has(block.id));
      const isActive = !multi && block.id === activeId;
      const isBranch = Boolean(hasChildren && hasChildren.has(block.id));
      const isCollapsed = Boolean(isBranch && collapsedIds && collapsedIds.has(block.id));
      const relDepth = Math.min(Math.max(0, Number(block.depth || 0) - baseDepth), 8);
      const props = {
        class: "outline-block" + (isMulti ? " multi-selected" : "") + (isActive ? " active" : "") + (isCollapsed ? " is-collapsed" : ""),
        role: "treeitem", "aria-selected": String(isMulti || isActive), "data-block-id": block.id,
      };
      if (relDepth > 0) props["data-depth"] = String(relDepth);
      const item = h("div", props);
      item.style.paddingLeft = relDepth * 18 + "px";
      if (isBranch) {
        const toggle = h("button", {
          type: "button", class: "outline-bullet outline-toggle",
          "aria-expanded": String(!isCollapsed), "aria-label": isCollapsed ? "Expand" : "Collapse",
        }, isCollapsed ? "▸" : "▾");
        if (onToggleCollapse) toggle.addEventListener("click", ev => { ev.stopPropagation(); onToggleCollapse(block.id); });
        item.append(toggle);
      }
      const kind = renderKind(block);
      const bullet = h("button", {
        type: "button",
        class: isCollapsed ? "outline-bullet is-collapsed" : "outline-bullet",
        draggable: true, "aria-label": "Drag block",
      }, kind ? kind.mark : block.question ? "◇" : "•");
      if (onZoom) bullet.addEventListener("click", ev => { ev.stopPropagation(); onZoom(block.id); });
      item.append(
        bullet,
        isActive && renderActive ? renderActive(block) : h("div", { class: "outline-text" }, ...renderText(block.display_text || block.text || " ", block))
      );
      if (isCollapsed && countHidden) {
        const hidden = countHidden(block.id);
        if (hidden > 0) {
          const pill = h("button", {
            type: "button", class: "outline-fold-count",
            "aria-label": `Expand ${hidden} hidden ${hidden === 1 ? "block" : "blocks"}`,
          }, `+${hidden}`);
          if (onToggleCollapse) pill.addEventListener("click", ev => { ev.stopPropagation(); onToggleCollapse(block.id); });
          item.append(pill);
        }
      }
      if (block.reference_count > 0) {
        item.append(h("span", { class: "outline-ref-count", title: `${block.reference_count} references` }, String(block.reference_count)));
      }
      if (kind) item.append(kind.open);
      if (onCreateRow) onCreateRow(item, bullet, block, isActive);
      fragment.append(item);
      if (kind?.inside) fragment.append(kind.inside);
      if (renderAfterRow) {
        const after = renderAfterRow(block, isActive);
        if (after) fragment.append(after);
      }
    }
    return { fragment, renderedCount: win.items.length, window: win };
  }

  function topLevelSelected(blocks, selectedIds) {
    const chosen = new Set(selectedIds);
    const parents = new Map(blocks.map(item => [item.id, item.parent_id ?? null]));
    const hasSelectedAncestor = id => {
      let cursor = parents.get(id) ?? null;
      const seen = new Set();
      while (cursor && !seen.has(cursor)) {
        if (chosen.has(cursor)) return true;
        seen.add(cursor);
        cursor = parents.get(cursor) ?? null;
      }
      return false;
    };
    return blocks.filter(item => chosen.has(item.id) && !hasSelectedAncestor(item.id));
  }

  function formatMarkdownOutline(blocks, selectedIds) {
    const roots = new Set(topLevelSelected(blocks, selectedIds).map(item => item.id));
    if (!roots.size) return "";
    const included = [], seen = new Set();
    for (let i = 0; i < blocks.length; i += 1) {
      if (!roots.has(blocks[i].id) || seen.has(blocks[i].id)) continue;
      for (let j = i, end = subtreeEnd(blocks, i); j < end; j += 1) {
        if (!seen.has(blocks[j].id)) { seen.add(blocks[j].id); included.push(blocks[j]); }
      }
    }
    if (!included.length) return "";
    const minDepth = Math.min(...included.map(item => Number(item.depth || 0)));
    const lines = [];
    for (const block of included) {
      const rel = Math.max(0, Number(block.depth || 0) - minDepth);
      const parts = String(block.text || "").split(/\r?\n/);
      lines.push("  ".repeat(rel) + "- " + (parts[0] || ""));
      for (let k = 1, cont = "  ".repeat(rel + 1); k < parts.length; k += 1) lines.push(cont + parts[k]);
    }
    return lines.join("\n");
  }

  function detectAutocompleteTrigger(text, caret) {
    if (typeof text !== "string" || !Number.isInteger(caret) || caret < 2 || caret > text.length) return null;
    const before = text.slice(0, caret);
    let best = null;
    for (const spec of [{ kind: "page", open: "[[", close: "]]" }, { kind: "block", open: "((", close: "))" }]) {
      const idx = before.lastIndexOf(spec.open);
      if (idx < 0) continue;
      const query = before.slice(idx + spec.open.length);
      if (query.includes("\n") || query.includes(spec.close) || query.includes(spec.open)) continue;
      if (!best || idx > best.start) {
        best = { kind: spec.kind, start: idx, caret, query, openToken: spec.open, closeToken: spec.close };
      }
    }
    return best;
  }

  function applyAutocompleteInsertion(text, trigger, insertToken) {
    if (!trigger || typeof insertToken !== "string") return { text, caret: trigger?.caret ?? text.length };
    let afterIndex = trigger.caret;
    if (text.slice(afterIndex, afterIndex + trigger.closeToken.length) === trigger.closeToken) afterIndex += trigger.closeToken.length;
    return { text: text.slice(0, trigger.start) + insertToken + text.slice(afterIndex), caret: trigger.start + insertToken.length };
  }

  function computeDropPosition(clientY, clientX, rect, bulletRightX) {
    const relY = (clientY - rect.top) / Math.max(1, rect.height);
    if (relY < 0.28) return "before";
    if (relY > 0.72) return clientX > bulletRightX + 22 ? "child" : "after";
    return "child";
  }

  function createHistory(limit = MAX_UNDO) {
    const cap = Math.max(1, Math.floor(limit));
    let undoStack = [], redoStack = [];
    const trim = stack => (stack.length > cap ? stack.slice(stack.length - cap) : stack);
    return {
      limit: cap,
      push(rev) { if (!rev) return; undoStack = trim([...undoStack, rev]); redoStack = []; },
      peekUndo() { return undoStack.length ? undoStack[undoStack.length - 1] : null; },
      peekRedo() { return redoStack.length ? redoStack[redoStack.length - 1] : null; },
      commitUndo(cur) {
        if (!undoStack.length) return null;
        const target = undoStack.pop();
        if (cur) redoStack = trim([...redoStack, cur]);
        return target;
      },
      commitRedo(cur) {
        if (!redoStack.length) return null;
        const target = redoStack.pop();
        if (cur) undoStack = trim([...undoStack, cur]);
        return target;
      },
      canUndo() { return undoStack.length > 0; },
      canRedo() { return redoStack.length > 0; },
      undoCount() { return undoStack.length; },
      redoCount() { return redoStack.length; },
      clear() { undoStack = []; redoStack = []; },
    };
  }

  function shouldHandleStructuralUndo(event, isInlineTextDirty) {
    if (!event || event.isComposing || isInlineTextDirty) return false;
    return Boolean((event.metaKey || event.ctrlKey) && !event.altKey && String(event.key || "").toLowerCase() === "z");
  }

  return {
    MAX_UNDO, DEFAULT_WINDOW_SIZE, buildIndex, blockIndex, subtreeEnd, isDescendantOrSelf,
    hiddenCount, zoomTrail, zoomedBlocks, contiguousSelection, stepSelection, topLevelSelected,
    formatMarkdownOutline, copiedList, shouldUseStructuredPaste, visibleOutlineBlocks, filterBlocks,
    sliceWindow, renderBlockFragment, detectAutocompleteTrigger, applyAutocompleteInsertion,
    computeDropPosition, createHistory, shouldHandleStructuralUndo,
  };
})();

if (typeof globalThis !== "undefined") {
  globalThis.NotebookOutline = NotebookOutline;
}

if (typeof Studio !== "undefined") {
  Studio.register("outline", async function render(ui) {
    const { root, state, selection, project, call, h, button, row, card, select, status, notice, changed } = ui;
    if (!project) { root.append(status("No project")); return; }
    state.history ||= NotebookOutline.createHistory(NotebookOutline.MAX_UNDO);
    if (state.historyProject !== project.id) {
      state.historyProject = project.id;
      state.history.clear();
    }
    if (selection?.pageID && state.lastSelectionPage !== selection.pageID) {
      state.pageId = selection.pageID;
      state.lastSelectionPage = selection.pageID;
    }

    let pageData = await call("outline/page", state.pageId ? { page_id: state.pageId } : {});
    if (!ui.active()) return;
    state.pageId = pageData.page_id;
    const inlineDisc = typeof globalThis !== "undefined" ? globalThis.NotebookInlineDiscussion : null;
    state.collapsedDiscussions ||= [];
    const collapsedDiscussions = new Set(state.collapsedDiscussions);
    let discussionsByBlock = {};
    async function loadDiscussions() {
      if (!inlineDisc || !pageData?.page_id) { discussionsByBlock = {}; return; }
      const res = await call("outline/block_discussions", { page_id: pageData.page_id });
      if (!ui.active()) return;
      discussionsByBlock = res?.discussions && typeof res.discussions === "object" ? res.discussions : {};
    }
    await loadDiscussions();
    if (!ui.active()) return;
    let index = NotebookOutline.buildIndex(pageData.blocks);
    let collapsedIds = new Set(pageData.blocks.filter(b => b.collapsed).map(b => b.id));
    let zoomId = state.zoomId && index.byId.has(state.zoomId) ? state.zoomId : null;
    let filterQuery = state.filterQuery || "";
    let windowOffset = Number(state.windowOffset || 0);
    let followActive = false;
    let activeId = state.activeId && index.byId.has(state.activeId)
      ? state.activeId : (pageData.blocks[0]?.id ?? null);
    let activeDraft = "", activeOriginal = "";
    let anchorId = state.anchorId || activeId, focusId = state.focusId || activeId;
    let selectedIds = new Set((state.selectedIds || []).filter(id => index.byId.has(id)));
    let draggingId = null, dropTarget = null, acState = null, acSeq = 0;

    const container = h("div", { class: "stack outline-surface" });
    const toolbarRow = h("div", { class: "row outline-toolbar" });
    const crumbBar = h("div", { class: "row outline-breadcrumbs", role: "navigation", "aria-label": "Zoom path", hidden: true });
    const bulkBar = h("div", { class: "row outline-bulkbar", hidden: true });
    const pagerBar = h("div", { class: "row outline-bulkbar", hidden: true });
    const listEl = h("div", { class: "stack outline-list", role: "tree", "aria-label": "Outline blocks" });
    const stateLabel = status("");
    const filterInput = h("input", { type: "search", value: filterQuery, placeholder: "Filter", "aria-label": "Filter blocks" });
    const popoverEl = h("div", { class: "outline-autocomplete", role: "listbox", hidden: true });

    const syncSelectedState = () => {
      Object.assign(state, { activeId, anchorId, focusId, selectedIds: [...selectedIds], filterQuery, windowOffset, zoomId });
    };

    const setSingleFocus = targetId => {
      selectedIds.clear();
      activeId = targetId ?? (pageData.blocks[0]?.id ?? null);
      anchorId = activeId; focusId = activeId; followActive = true;
      const idx = activeId ? index.byId.get(activeId) : undefined;
      activeOriginal = idx !== undefined ? pageData.blocks[idx].text : "";
      activeDraft = activeOriginal;
    };

    const rebuildPageIndex = next => {
      pageData = next;
      state.pageId = next.page_id;
      index = NotebookOutline.buildIndex(pageData.blocks);
      if (zoomId && !index.byId.has(zoomId)) zoomId = null;
      collapsedIds = new Set([...collapsedIds].filter(id => index.byId.has(id)));
      for (const blk of pageData.blocks) if (blk.collapsed) collapsedIds.add(blk.id);
    };

    async function switchPage(id) {
      await commitDirtyIfNeeded();
      state.pageId = id; zoomId = null; windowOffset = 0;
      rebuildPageIndex(await call("outline/page", { page_id: id }));
      setSingleFocus(pageData.blocks[0]?.id ?? null);
      syncSelectedState();
      await loadDiscussions();
      if (ui.active()) paint();
    }

    function openLinkedPage(title, pageId) {
      const pages = pageData.pages || [];
      const needle = String(title || "").trim().toLowerCase();
      const target = (pageId && pages.find(p => p.id === pageId))
        || pages.find(p => String(p.title || "").toLowerCase() === needle);
      if (target) { void ui.action(() => switchPage(target.id)); return; }
      filterQuery = title || ""; filterInput.value = filterQuery; windowOffset = 0;
      syncSelectedState(); paint();
    }

    function setZoom(targetId) {
      const next = targetId && index.byId.has(targetId) ? (targetId === zoomId ? null : targetId) : null;
      if (next) collapsedIds.delete(next);
      zoomId = next; windowOffset = 0;
      if (next) setSingleFocus(next);
      syncSelectedState(); paint();
    }

    const isDirty = () => activeId != null && activeDraft !== activeOriginal;

    async function mutate(actionName, params, { recordUndo = true, keepSelection = false } = {}) {
      const priorRevision = pageData.revision;
      const next = await call("outline/" + actionName, { revision: priorRevision, ...params });
      if (!ui.active()) return null;
      if (recordUndo && next.revision !== priorRevision) state.history.push(priorRevision);
      rebuildPageIndex(next);
      if (!keepSelection) {
        setSingleFocus(next.focus_block_id);
      } else {
        selectedIds = new Set([...selectedIds].filter(id => index.byId.has(id)));
        const idx = activeId ? index.byId.get(activeId) : undefined;
        activeOriginal = idx !== undefined ? pageData.blocks[idx].text : "";
        activeDraft = activeOriginal;
      }
      closeAutocomplete();
      syncSelectedState();
      await loadDiscussions();
      if (!ui.active()) return next;
      paint();
      void changed();
      return next;
    }

    async function commitDirtyIfNeeded() {
      if (!isDirty() || !pageData.page_id || !activeId) return;
      await mutate("edit", { page_id: pageData.page_id, block_id: activeId, text: activeDraft }, { recordUndo: true });
    }

    async function runStructuralUndo(isRedo) {
      const target = isRedo ? state.history.peekRedo() : state.history.peekUndo();
      if (!target) return;
      const currentRev = pageData.revision;
      const next = await call("outline/restore", { revision: currentRev, target_revision: target, page_id: pageData.page_id });
      if (!ui.active()) return;
      if (isRedo) state.history.commitRedo(currentRev);
      else state.history.commitUndo(currentRev);
      rebuildPageIndex(next);
      setSingleFocus(pageData.blocks[0]?.id ?? null);
      closeAutocomplete();
      syncSelectedState();
      await loadDiscussions();
      if (!ui.active()) return;
      stateLabel.textContent = isRedo ? "Redone" : "Undone";
      paint();
      void changed();
    }

    async function copySelection() {
      const ids = selectedIds.size > 1 ? [...selectedIds] : (activeId ? [activeId] : []);
      if (!ids.length) return;
      const markdown = NotebookOutline.formatMarkdownOutline(pageData.blocks, ids);
      if (!markdown) return;
      await NotebookParts.put(markdown, NotebookParts.copiedLines(pageData, ids));
      stateLabel.textContent = "Copied";
    }

    async function runBulk(kind) {
      const ids = selectedIds.size > 1 ? [...selectedIds] : (activeId ? [activeId] : []);
      if (!ids.length || !pageData.page_id) return;
      await commitDirtyIfNeeded();
      const action = kind === "delete" ? "bulk_delete" : "bulk_" + kind;
      await mutate(action, { page_id: pageData.page_id, block_ids: ids }, { keepSelection: kind !== "delete" && selectedIds.size > 1 });
    }

    function closeAutocomplete() {
      acState = null; acSeq += 1; popoverEl.hidden = true; popoverEl.replaceChildren();
    }

    function renderAutocomplete() {
      if (!acState || !acState.items.length) { popoverEl.hidden = true; popoverEl.replaceChildren(); return; }
      popoverEl.hidden = false;
      popoverEl.replaceChildren(...acState.items.map((item, idx) => h("button", {
        type: "button", role: "option", "aria-selected": String(idx === acState.index),
        class: "item" + (idx === acState.index ? " selected" : ""),
        onmousedown: ev => { ev.preventDefault(); acceptAutocomplete(idx); },
      },
        h("strong", {}, NotebookMath.brief(h, item.title)),
        item.excerpt && item.excerpt !== item.title ? h("span", { class: "muted small" }, NotebookMath.brief(h, item.excerpt)) : null)));
    }

    function acceptAutocomplete(idx) {
      if (!acState || !acState.items[idx] || !acState.textarea) return;
      const applied = NotebookOutline.applyAutocompleteInsertion(acState.textarea.value, acState.trigger, acState.items[idx].insert_token);
      acState.textarea.value = applied.text;
      acState.textarea.setSelectionRange(applied.caret, applied.caret);
      activeDraft = applied.text;
      closeAutocomplete();
      stateLabel.textContent = isDirty() ? "Unsaved" : "";
    }

    async function updateAutocomplete(textarea) {
      const trigger = NotebookOutline.detectAutocompleteTrigger(textarea.value, textarea.selectionStart);
      if (!trigger) { closeAutocomplete(); return; }
      const token = ++acSeq;
      const reply = await call("outline/autocomplete", {
        query: trigger.query, kind: trigger.kind, limit: 10, page_id: pageData.page_id, exclude_block_id: activeId,
      });
      if (token !== acSeq || !ui.active() || !textarea.isConnected) return;
      acState = { trigger, items: reply.candidates || [], index: 0, textarea };
      renderAutocomplete();
    }

    filterInput.addEventListener("input", () => {
      filterQuery = filterInput.value; windowOffset = 0; syncSelectedState(); paint();
    });

    function paintToolbar() {
      const pageOpts = (pageData.pages || []).map(p => [p.id, p.title]);
      const picker = pageOpts.length
        ? select(pageOpts, pageData.page_id, id => switchPage(id))
        : status(pageData.page_title || "Today");
      if (pageOpts.length) picker.setAttribute("aria-label", "Page");
      const undoBtn = button("Undo", () => runStructuralUndo(false), "quiet");
      undoBtn.disabled = !state.history.canUndo();
      const redoBtn = button("Redo", () => runStructuralUndo(true), "quiet");
      redoBtn.disabled = !state.history.canRedo();
      toolbarRow.replaceChildren(
        picker, filterInput,
        button("+ Block", async () => { await commitDirtyIfNeeded(); await mutate("append", { page_id: pageData.page_id, text: "" }); }),
        undoBtn, redoBtn, stateLabel
      );
      const trail = zoomId ? NotebookOutline.zoomTrail(pageData.blocks, zoomId, index) : [];
      crumbBar.hidden = trail.length === 0;
      if (trail.length) {
        const nodes = [h("button", { type: "button", class: "outline-crumb", onclick: () => setZoom(null) }, pageData.page_title || "Page")];
        const brief = txt => { const s = String(txt || "Block").replace(/\s+/g, " ").trim(); return s.length > 34 ? s.slice(0, 33) + "…" : s; };
        for (let i = 0; i < trail.length; i += 1) {
          const blk = trail[i], last = i === trail.length - 1;
          nodes.push(h("span", { class: "outline-crumb-sep", "aria-hidden": "true" }, "›"));
          nodes.push(last
            ? h("span", { class: "outline-crumb-current" }, brief(blk.display_text || blk.text))
            : h("button", { type: "button", class: "outline-crumb", onclick: () => setZoom(blk.id) }, brief(blk.display_text || blk.text)));
        }
        crumbBar.replaceChildren(...nodes);
      }
      const multi = selectedIds.size > 1;
      bulkBar.hidden = !multi;
      if (multi) {
        bulkBar.replaceChildren(
          h("span", { class: "pill" }, selectedIds.size + " selected"),
          button("Indent", () => runBulk("indent"), "quiet"),
          button("Outdent", () => runBulk("outdent"), "quiet"),
          button("Copy", () => copySelection(), "quiet"),
          button("Delete", () => runBulk("delete"), "quiet")
        );
      }
    }

    function clearDropClasses() {
      for (const node of listEl.querySelectorAll(".drop-before,.drop-after,.drop-child")) {
        node.classList.remove("drop-before", "drop-after", "drop-child");
      }
    }

    function buildActiveEditor(block) {
      activeOriginal = block.text;
      activeDraft = block.text;
      const wrap = h("div", { class: "outline-editor-wrap" });
      const area = h("textarea", {
        class: "outline-input", value: activeDraft, rows: 1, spellcheck: false, "aria-label": "Block text",
      });
      // The box is as tall as its words; WebKit before 26.2 cannot do that in CSS.
      const fit = () => { area.style.height = "auto"; area.style.height = area.scrollHeight + 2 + "px"; };
      const mustFit = globalThis.CSS?.supports?.("field-sizing", "content") === false;
      if (mustFit) requestAnimationFrame(fit);
      area.addEventListener("input", () => {
        if (mustFit) fit();
        activeDraft = area.value;
        stateLabel.textContent = isDirty() ? "Unsaved" : "";
        void ui.action(() => updateAutocomplete(area));
      });
      area.addEventListener("paste", ev => {
        const [raw, html] = ["text/plain", "text/html"].map(type => ev.clipboardData?.getData(type));
        if (NotebookPageBlocks.inCode(area.value, area.selectionStart) || !NotebookOutline.shouldUseStructuredPaste(raw)) return;
        ev.preventDefault();
        void ui.action(async () => {
          await commitDirtyIfNeeded();
          const res = await mutate("paste_blocks", {
            page_id: pageData.page_id, anchor_block_id: block.id, expected_revision: pageData.revision,
            raw_text: raw, raw_html: NotebookOutline.copiedList(html),
          });
          if (res) stateLabel.textContent = "Pasted " + Number(res.pasted_count || 0);
        });
      });
      area.addEventListener("keydown", ev => {
        if (ev.isComposing) return;
        if (acState && !popoverEl.hidden) {
          if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
            ev.preventDefault();
            acState.index = (acState.index + (ev.key === "ArrowDown" ? 1 : -1) + acState.items.length) % acState.items.length;
            renderAutocomplete();
            return;
          }
          if (ev.key === "Enter" || ev.key === "Tab") { ev.preventDefault(); acceptAutocomplete(acState.index); return; }
          if (ev.key === "Escape") { ev.preventDefault(); closeAutocomplete(); return; }
        }
        if (ev.shiftKey && (ev.key === "ArrowUp" || ev.key === "ArrowDown")) {
          ev.preventDefault();
          void ui.action(async () => {
            await commitDirtyIfNeeded();
            const s = NotebookOutline.stepSelection(pageData.blocks, anchorId || block.id, focusId || block.id, ev.key === "ArrowUp" ? -1 : 1, index.byId);
            anchorId = s.anchorId; focusId = s.focusId; selectedIds = new Set(s.selectedIds);
            syncSelectedState(); paint();
          });
          return;
        }
        if (ev.key === "Tab") { ev.preventDefault(); if (!NotebookPageBlocks.indents(area)) void ui.action(() => runBulk(ev.shiftKey ? "outdent" : "indent")); return; }
        if (ev.key === "Enter" && !ev.shiftKey && !NotebookPageBlocks.keepsReturn(area.value, area.selectionStart)) {
          ev.preventDefault();
          void ui.action(() => mutate("split", {
            page_id: pageData.page_id, block_id: block.id, offset: area.selectionStart, edited_text: area.value,
          }));
          return;
        }
        if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "s") { ev.preventDefault(); void ui.action(() => commitDirtyIfNeeded()); }
      });
      wrap.append(area, popoverEl);
      return wrap;
    }

    function bindRowEvents(item, bullet, block, isActive) {
      bullet.addEventListener("dragstart", ev => {
        draggingId = block.id;
        ev.dataTransfer.effectAllowed = "move";
        ev.dataTransfer.setData("text/plain", block.id);
        item.classList.add("dragging");
      });
      bullet.addEventListener("dragend", () => {
        draggingId = null; dropTarget = null; item.classList.remove("dragging"); clearDropClasses();
      });
      item.addEventListener("dragover", ev => {
        if (!draggingId || NotebookOutline.isDescendantOrSelf(pageData.blocks, draggingId, block.id, index.byId)) return;
        ev.preventDefault();
        ev.dataTransfer.dropEffect = "move";
        const position = NotebookOutline.computeDropPosition(ev.clientY, ev.clientX, item.getBoundingClientRect(), bullet.getBoundingClientRect().right);
        clearDropClasses();
        item.classList.add("drop-" + position);
        dropTarget = { targetId: block.id, position };
      });
      item.addEventListener("drop", ev => {
        ev.preventDefault();
        const src = draggingId; const dest = dropTarget;
        draggingId = null; dropTarget = null; clearDropClasses();
        if (!src || !dest || NotebookOutline.isDescendantOrSelf(pageData.blocks, src, dest.targetId, index.byId)) return;
        void ui.action(async () => {
          await commitDirtyIfNeeded();
          await mutate("move", { page_id: pageData.page_id, block_id: src, target_id: dest.targetId, position: dest.position });
        });
      });
      item.addEventListener("click", ev => {
        if (ev.shiftKey) {
          ev.preventDefault();
          selectedIds = new Set(NotebookOutline.contiguousSelection(pageData.blocks, anchorId || block.id, block.id, index.byId));
          focusId = block.id; syncSelectedState(); paint();
        } else if (!isActive) {
          void ui.action(async () => { await commitDirtyIfNeeded(); setSingleFocus(block.id); syncSelectedState(); paint(); });
        }
      });
    }

    function paint() {
      paintToolbar();
      if (!pageData.blocks.length) { pagerBar.hidden = true; listEl.replaceChildren(status("No blocks")); return; }
      const scope = NotebookOutline.zoomedBlocks(pageData.blocks, zoomId, index.byId);
      const visible = NotebookOutline.filterBlocks(scope.items, filterQuery, collapsedIds);
      if (!visible.length) { pagerBar.hidden = true; listEl.replaceChildren(status("No matches")); return; }
      if (followActive && activeId) {
        followActive = false;
        const pos = visible.findIndex(b => b.id === activeId);
        if (pos >= 0 && (pos < windowOffset || pos >= windowOffset + NotebookOutline.DEFAULT_WINDOW_SIZE)) {
          windowOffset = Math.max(0, pos - 24);
        }
      }
      const inlineOpts = {
        onPageClick: (title, pageId) => openLinkedPage(title, pageId),
        onBlockRefClick: uid => { if (index.byId.has(uid)) { setSingleFocus(uid); syncSelectedState(); paint(); } },
      };
      const rendered = NotebookOutline.renderBlockFragment(document, visible, {
        h, activeId, selectedIds, hasChildren: index.hasChildren, collapsedIds,
        countHidden: id => NotebookOutline.hiddenCount(pageData.blocks, id, index.byId),
        baseDepth: scope.baseDepth, offset: windowOffset, windowSize: NotebookOutline.DEFAULT_WINDOW_SIZE,
        renderActive: buildActiveEditor, onCreateRow: bindRowEvents,
        onZoom: id => void ui.action(async () => { await commitDirtyIfNeeded(); setZoom(id); }),
        renderText: (text, block) => NotebookPageBlocks.draw(ui, text, block.parts, block.macros, inlineOpts),
        renderKind: block => block.holds ? NotebookBlockKinds.outlineRow(ui, block, commitDirtyIfNeeded) : null,
        onToggleCollapse: id => { if (collapsedIds.has(id)) collapsedIds.delete(id); else collapsedIds.add(id); paint(); },
        renderAfterRow: inlineDisc ? block => {
          const items = discussionsByBlock[block.id];
          if (!items || !items.length) return null;
          return inlineDisc.renderBlockDiscussions(h, block, items, {
            call, show: ui.show, focusThread: ui.focusThread, switchMode: ui.switchMode, action: ui.action,
            revision: pageData.revision, collapsedIds: collapsedDiscussions,
            onToggleCollapse: (tid, isCol) => {
              if (isCol) collapsedDiscussions.add(tid); else collapsedDiscussions.delete(tid);
              state.collapsedDiscussions = [...collapsedDiscussions];
            },
            onForked: async () => { await loadDiscussions(); if (ui.active()) paint(); },
          });
        } : null,
      });
      windowOffset = rendered.window.start;
      pagerBar.hidden = !rendered.window.windowed;
      if (rendered.window.windowed) {
        const w = rendered.window;
        const stepPage = delta => {
          windowOffset = Math.max(0, Math.min(w.total - NotebookOutline.DEFAULT_WINDOW_SIZE, w.start + delta));
          syncSelectedState(); paint();
        };
        const prevBtn = button("Prev", () => stepPage(-NotebookOutline.DEFAULT_WINDOW_SIZE), "quiet");
        prevBtn.disabled = w.start === 0;
        const nextBtn = button("Next", () => stepPage(NotebookOutline.DEFAULT_WINDOW_SIZE), "quiet");
        nextBtn.disabled = w.end >= w.total;
        pagerBar.replaceChildren(h("span", { class: "pill" }, `${w.start + 1}–${w.end} / ${w.total}`), prevBtn, nextBtn);
      }
      listEl.replaceChildren(rendered.fragment);
    }

    container.tabIndex = 0;
    container.addEventListener("keydown", ev => {
      if (NotebookOutline.shouldHandleStructuralUndo(ev, isDirty())) {
        ev.preventDefault(); void ui.action(() => runStructuralUndo(ev.shiftKey)); return;
      }
      if (ev.key === "Escape" && selectedIds.size <= 1 && zoomId) {
        ev.preventDefault(); setZoom(null); return;
      }
      if (selectedIds.size <= 1) return;
      if (ev.shiftKey && (ev.key === "ArrowUp" || ev.key === "ArrowDown")) {
        ev.preventDefault();
        const stepped = NotebookOutline.stepSelection(pageData.blocks, anchorId, focusId, ev.key === "ArrowUp" ? -1 : 1, index.byId);
        anchorId = stepped.anchorId; focusId = stepped.focusId; selectedIds = new Set(stepped.selectedIds);
        syncSelectedState(); paint();
      } else if (ev.key === "Tab") {
        ev.preventDefault(); void ui.action(() => runBulk(ev.shiftKey ? "outdent" : "indent"));
      } else if (ev.key === "Backspace" || ev.key === "Delete") {
        ev.preventDefault(); void ui.action(() => runBulk("delete"));
      } else if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "c") {
        ev.preventDefault(); void ui.action(() => copySelection());
      } else if (ev.key === "Escape") {
        ev.preventDefault(); selectedIds.clear(); syncSelectedState(); paint();
      }
    });
    container.addEventListener("copy", ev => {
      if (selectedIds.size > 1 && ev.clipboardData) { ev.preventDefault(); void copySelection(); }
    });

    container.append(card(null, toolbarRow, crumbBar, bulkBar, pagerBar, listEl));
    root.append(container);
    paint();
  });
}
