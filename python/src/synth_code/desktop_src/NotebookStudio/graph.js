window.NotebookGraph = (() => {
  const KINDS = {
    question: {label: "Questions", singular: "Question", token: "--g-question", fallback: "#006958"},
    claim: {label: "Claims", singular: "Claim", token: "--g-claim", fallback: "#2f5d8a"},
    assumption: {label: "Assumptions", singular: "Assumption", token: "--g-assumption", fallback: "#9a6715"},
    evidence: {label: "Evidence", singular: "Evidence", token: "--g-evidence", fallback: "#1d7849"},
    experiment: {label: "Experiments", singular: "Experiment", token: "--g-experiment", fallback: "#3559b8"},
    proof: {label: "Proofs", singular: "Proof", token: "--g-proof", fallback: "#6d4298"},
    paper: {label: "Papers", singular: "Paper", token: "--g-paper", fallback: "#9e4b3a"},
    page: {label: "Pages", singular: "Page", token: "--g-page", fallback: "#66696d"},
    thread: {label: "Threads", singular: "Thread", token: "--g-thread", fallback: "#56677a"},
  };
  const CHIPS = [
    {id: "all", label: "All"},
    {id: "questions", label: "Questions", kinds: ["question"]},
    {id: "evidence", label: "Evidence", kinds: ["evidence"]},
    {id: "proofs", label: "Proofs", kinds: ["proof"]},
    {id: "papers", label: "Papers", kinds: ["paper"]},
    {id: "stale", label: "Stale", only_stale: true},
  ];
  const KIND_CHIPS = [
    {id: "all", label: "All"},
    {id: "pages", label: "Pages", kinds: ["page"]},
    {id: "questions", label: "Questions", kinds: ["question"]},
    {id: "claims", label: "Claims", kinds: ["claim"]},
    {id: "assumptions", label: "Assumptions", kinds: ["assumption"]},
    {id: "evidence", label: "Evidence", kinds: ["evidence"]},
    {id: "experiments", label: "Experiments", kinds: ["experiment"]},
    {id: "lean", label: "Lean", kinds: ["proof"]},
    {id: "papers", label: "Papers", kinds: ["paper"]},
    {id: "threads", label: "Threads", kinds: ["thread"]},
  ];
  const TOGGLE_CHIPS = [
    {id: "stale", key: "onlyStale", param: "only_stale", label: "Stale"},
    {id: "orphans", key: "onlyOrphans", param: "only_orphans", label: "Unlinked"},
    {id: "unbacked", key: "onlyUnbacked", param: "only_unbacked", label: "Unbacked claims"},
  ];
  function filterParams(state) {
    const params = {};
    const chipId = state.chip || "all";
    const chip = KIND_CHIPS.find(c => c.id === chipId) || CHIPS.find(c => c.id === chipId) || KIND_CHIPS[0];
    if (chip.kinds) params.kinds = chip.kinds;
    if (chip.only_stale || state.onlyStale) params.only_stale = true;
    if (state.onlyOpen) params.only_open = true;
    if (state.onlyOrphans) params.only_orphans = true;
    if (state.onlyUnbacked) params.only_unbacked = true;
    if (state.focusNodeId) {
      params.focus_node_id = state.focusNodeId;
      params.hop_depth = [1, 2, 3].includes(state.hopDepth) ? state.hopDepth : 1;
    }
    return params;
  }
  function nodeRadius(node) {
    return 4.5 + Math.min(8, Math.sqrt(Math.max(0, node.degree || 0)) * 1.9);
  }
  function worldToScreen(x, y, view, width, height) {
    return {
      x: width * 0.5 + (x - view.cx) * view.scale,
      y: height * 0.5 + (y - view.cy) * view.scale,
    };
  }
  function screenToWorld(sx, sy, view, width, height) {
    return {
      x: view.cx + (sx - width * 0.5) / view.scale,
      y: view.cy + (sy - height * 0.5) / view.scale,
    };
  }
  function fitTransform(nodes, width, height) {
    if (!nodes || !nodes.length) return {cx: 0, cy: 0, scale: 1};
    let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
    for (const n of nodes) {
      if (n.x < minX) minX = n.x;
      if (n.x > maxX) maxX = n.x;
      if (n.y < minY) minY = n.y;
      if (n.y > maxY) maxY = n.y;
    }
    const spanX = Math.max(120, maxX - minX + 96);
    const spanY = Math.max(120, maxY - minY + 96);
    const padW = Math.max(120, width - 48);
    const padH = Math.max(120, height - 48);
    const scale = Math.max(0.14, Math.min(2.4, Math.min(padW / spanX, padH / spanY)));
    return {cx: (minX + maxX) * 0.5, cy: (minY + maxY) * 0.5, scale};
  }
  function hitTest(nodes, wx, wy, scale) {
    const pad = 6 / Math.max(0.15, scale);
    let best = null, bestDist = Infinity;
    for (const n of nodes) {
      const r = nodeRadius(n) / Math.max(0.35, Math.min(1.4, scale)) + pad;
      const dx = n.x - wx, dy = n.y - wy;
      const dist = Math.hypot(dx, dy);
      if (dist <= r && dist < bestDist) {
        best = n;
        bestDist = dist;
      }
    }
    return best;
  }
  function navigateTarget(node, beside = false) {
    if (!node) return null;
    if (node.kind === "page" && node.page_id) {
      return {method: beside ? "beside" : "navigate", args: [node.page_id, null]};
    }
    if (["question", "claim", "assumption"].includes(node.kind) && node.page_id) {
      return {method: beside ? "beside" : "navigate", args: [node.page_id, node.block_id || null]};
    }
    if (node.kind === "evidence") {
      if (node.evidence_revision) return {method: "show", args: ["evidence", {revision: node.evidence_revision}]};
      if (node.page_id) return {method: beside ? "beside" : "navigate", args: [node.page_id, node.block_id || null]};
    }
    if (node.kind === "experiment") {
      const path = node.file_path || "";
      if (path.endsWith(".py")) return {method: "show", args: ["experiment", {codePath: path, cellReview: null}]};
      if (path.endsWith(".json")) {
        return {method: "show", args: ["experiment", {comparisonPath: path, comparison: null, restoreTrial: {path}, comparisonRevision: null}]};
      }
      return {method: "show", args: ["experiment", {}]};
    }
    if (node.kind === "proof") {
      return {method: "show", args: ["theory", {
        file: node.file_path || "",
        name: node.declaration_name || "",
        declarations: null,
        preview: null,
        request: null,
      }]};
    }
    if (node.kind === "paper") {
      return {method: "show", args: ["paper", {path: node.file_path || "", loaded: null, review: null, line: node.line || 1}]};
    }
    if (node.kind === "thread" && node.thread_id) {
      return {method: "focusThread", args: [node.thread_id]};
    }
    return null;
  }
  // A large graph seen whole names its most linked objects. Closer in, every name may stand.
  const LARGE_GRAPH = 75, NAMES_WHEN_WHOLE = 24, CLOSE = 1.15;
  // A name is drawn whole and on free ground, or not at all, the most linked objects first. Right of
  // its mark is the first choice, then left. Only what the person points at or chose always has one.
  function placeLabels(wanted, marks, size, most, measure) {
    const taken = marks.map(m => ({id: m.id, left: m.x - m.r, right: m.x + m.r, top: m.y - m.r, bottom: m.y + m.r}));
    const placed = [];
    for (const item of wanted) {
      if (placed.length >= most && !item.always) continue;
      const wide = measure(item.text), gap = item.r + 5, last = size.width - wide - 4;
      const row = Math.max(9, Math.min(item.y, size.height - 9));
      const box = [item.x + gap, item.x - gap - wide].filter(left => left >= 4 && left <= last && row === item.y)
        .map(left => ({left, right: left + wide, top: row - 7, bottom: row + 7}))
        .find(a => taken.every(b => b.id === item.id ||
          a.right < b.left || b.right < a.left || a.bottom < b.top || b.bottom < a.top));
      if (!box && !item.always) continue;
      const left = box ? box.left : Math.max(4, Math.min(item.x + gap, last));
      taken.push({left, right: left + wide, top: row - 7, bottom: row + 7});
      placed.push({text: item.text, x: left, y: row, alpha: item.alpha});
    }
    return placed;
  }
  return {
    KINDS, CHIPS, KIND_CHIPS, TOGGLE_CHIPS, LARGE_GRAPH, NAMES_WHEN_WHOLE, CLOSE, filterParams, nodeRadius, placeLabels,
    worldToScreen, screenToWorld, fitTransform, hitTest, navigateTarget,
  };
})();

Studio.register("graph", async function render(ui) {
  const {root, state, project, selection, call, h, row, button, status, card, input, select, refresh, show, navigate, beside, focusThread} = ui;
  if (!project) {
    root.append(status("No project"));
    return;
  }
  const G = window.NotebookGraph;
  state.chip ||= "all";
  state.hopDepth ||= 1;
  state.query ||= "";

  const params = G.filterParams(state);
  let data;
  try {
    data = await call("graph/view", params);
  } catch (error) {
    if (error.code === "unknown_focus_node" && state.focusNodeId) {
      state.focusNodeId = null;
      ui.notice("Focused object removed", "warn");
      data = await call("graph/view", G.filterParams(state));
    } else {
      throw error;
    }
  }
  if (!ui.active()) return;

  const nodes = data.nodes || [];
  const edges = data.edges || [];
  const clusters = data.clusters || [];
  const stats = data.stats || {};
  const nodeById = new Map(nodes.map(n => [n.id, n]));
  const adj = new Map();
  for (const e of edges) {
    if (!adj.has(e.source)) adj.set(e.source, new Set());
    if (!adj.has(e.target)) adj.set(e.target, new Set());
    adj.get(e.source).add(e.target);
    adj.get(e.target).add(e.source);
  }

  // The filter is also the key: a kind's colour, its name and how many are shown.
  const filterBar = row(...G.KIND_CHIPS.map(chip => {
    const active = state.chip === chip.id;
    const shown = clusters.find(c => c.kind === chip.kinds?.[0]);
    const b = button(chip.label, async () => {
      state.chip = active ? "all" : chip.id;
      state.view = null;
      await refresh();
    }, active ? "chip graph-kind selected" : "chip graph-kind");
    if (chip.kinds) b.append(h("span", {class: "graph-dot kind-" + chip.kinds[0]}));
    if (shown) b.append(h("span", {class: "muted"}, String(shown.node_count)));
    b.setAttribute("aria-pressed", String(active));
    return b;
  }));

  const toggleBar = row(...G.TOGGLE_CHIPS.map(toggle => {
    const active = !!state[toggle.key];
    const b = button(toggle.label, async () => {
      state[toggle.key] = !state[toggle.key];
      state.view = null;
      await refresh();
    }, active ? "chip selected" : "chip");
    b.setAttribute("aria-pressed", String(active));
    return b;
  }));

  const currentSelectionId = selection?.blockID && nodeById.has("block:" + selection.blockID)
    ? "block:" + selection.blockID
    : selection?.pageID && nodeById.has("page:" + selection.pageID)
      ? "page:" + selection.pageID
      : null;

  const searchBox = input(state.query, "Filter nodes", value => {
    state.query = value;
    schedulePaint();
  });
  searchBox.setAttribute("aria-label", "Filter graph nodes");

  const focusControls = [];
  if (state.focusNodeId) {
    // A filter may hide the object in focus. Its name stays.
    const focusNode = nodeById.get(state.focusNodeId);
    if (focusNode) state.focusTitle = {id: focusNode.id, title: focusNode.title};
    const focusTitle = state.focusTitle?.id === state.focusNodeId ? state.focusTitle.title : "Not shown";
    const hopSelect = select([["1", "1 hop"], ["2", "2 hops"], ["3", "3 hops"]], String(state.hopDepth), async val => {
      state.hopDepth = Number(val);
      state.view = null;
      await refresh();
    });
    hopSelect.setAttribute("aria-label", "Hop depth");
    focusControls.push(
      h("span", {class: "pill"}, NotebookMath.line(focusTitle).slice(0, 32)),
      hopSelect,
      button("Clear", async () => {
        state.focusNodeId = null;
        state.view = null;
        await refresh();
      }, "quiet")
    );
  } else if (currentSelectionId) {
    focusControls.push(button("Focus selection", async () => {
      state.focusNodeId = currentSelectionId;
      state.view = null;
      await refresh();
    }, "quiet"));
  }

  const statItems = [
    status((stats.node_count ?? nodes.length) + " nodes · " + (stats.edge_count ?? edges.length) + " edges"),
  ];
  if (stats.stale_nodes > 0) statItems.push(status(stats.stale_nodes + " stale", "bad"));
  if (stats.orphan_nodes > 0) statItems.push(status(stats.orphan_nodes + " unlinked", "warn"));
  if (stats.unbacked_claims > 0) statItems.push(status(stats.unbacked_claims + " unbacked", "warn"));
  if (stats.open_obligations > 0) statItems.push(status(stats.open_obligations + " open", "warn"));
  if (stats.truncated) statItems.push(status("Top " + stats.node_count, "warn"));
  statItems.push(...NotebookParts.limited(status, stats.limited));
  if (stats.files_complete === false) statItems.push(status("Some files not read", "warn"));

  const summaryHost = h("div", {class: "stack"});
  async function loadSummary() {
    const report = await call("graph/summary", G.filterParams(state));
    if (!ui.active()) return;
    summaryHost.replaceChildren(
      h("details", {open: true},
        h("summary", {}, "Graph summary"),
        row(button("Close", () => summaryHost.replaceChildren(), "quiet")),
        h("pre", {class: "mono"}, JSON.stringify(report, null, 2)))
    );
  }

  const focusedRec = state.focusNodeId ? nodeById.get(state.focusNodeId) : null;
  const mentionedPageId = focusedRec?.page_id || selection?.pageID || null;
  // Text elsewhere that names this page without a link. Not a count of objects, so it has its own word.
  const mentionsSummary = h("summary", {});
  const mentionsList = h("div", {class: "list"});
  const mentionsDrawer = mentionedPageId
    ? h("details", {class: "graph-mentions", hidden: true}, mentionsSummary, mentionsList)
    : null;

  async function loadMentions() {
    if (!mentionedPageId || !mentionsDrawer) return;
    const report = await call("graph/unlinked", {page_id: mentionedPageId});
    if (!ui.active()) return;
    const mentions = report.mentions || [];
    mentionsDrawer.hidden = !mentions.length;
    mentionsSummary.textContent = "Mentions (" + (report.count ?? mentions.length) + ")";
    mentionsList.replaceChildren(...mentions.map(m =>
      h("div", {class: "item"},
        row(
          h("div", {class: "stack grow"},
            h("span", {class: "muted small"}, m.page_title || m.page_id),
            h("span", {class: "small"}, NotebookMath.brief(h, m.snippet || m.matched_text))),
          button("Open", () => navigate(m.page_id, m.block_id), "quiet"),
          button("Link", async () => {
            await call("graph/link_mention", {
              page_id: mentionedPageId,
              block_id: m.block_id,
              start: m.start,
              end: m.end,
              revision: m.revision,
            });
            if (ui.changed) await ui.changed();
            else await refresh();
          }, "primary")))));
  }

  const canvas = h("canvas", {class: "graph-canvas", tabindex: 0, role: "group", "aria-label": "Research object graph"});
  const tooltip = h("div", {class: "graph-tooltip", role: "status", hidden: true});
  const stage = h("div", {class: "graph-stage"}, canvas, tooltip);
  const named = (control, label) => { control.setAttribute("aria-label", label); return control; };
  const zoomRow = row(
    searchBox,
    ...focusControls,
    button("Summary", loadSummary, "quiet"),
    h("span", {class: "graph-zoom"},
      named(button("−", () => zoomBy(0.78), "quiet"), "Zoom out"),
      named(button("+", () => zoomBy(1.28), "quiet"), "Zoom in"),
      button("Fit", () => fitView(), "quiet"))
  );
  zoomRow.classList.add("graph-controls");

  root.append(
    card("Research graph",
      filterBar,
      toggleBar,
      zoomRow,
      row(...statItems),
      nodes.length ? stage : status("No matching objects"),
      mentionsDrawer,
      summaryHost)
  );
  if (!nodes.length) {
    ui.onMount(() => { if (mentionedPageId) void ui.action(loadMentions); });
    return;
  }

  let view = state.view || null;
  let hovered = null;
  let dragging = false;
  let dragStart = null;
  let dragOrigin = null;
  let dragMoved = 0;
  let rafPending = false;

  function themeColors() {
    const cs = getComputedStyle(document.documentElement);
    const read = (token, fb) => (cs.getPropertyValue(token) || "").trim() || fb;
    const kinds = {};
    for (const [k, meta] of Object.entries(G.KINDS)) kinds[k] = read(meta.token, meta.fallback);
    return {
      ink: read("--ink", "#292c30"),
      muted: read("--muted", "#5f6266"),
      line: read("--border-strong", "#c0c2c5"),
      surface: read("--surface", "#ffffff"),
      accent: read("--accent", "#006958"),
      focus: read("--focus", "#0e7c69"),
      good: read("--good", "#146750"),
      bad: read("--bad", "#ac392f"),
      warn: read("--warn", "#925611"),
      kinds,
    };
  }

  function canvasSize() {
    const rect = stage.getBoundingClientRect();
    return {w: Math.max(240, Math.floor(rect.width || 620)), h: Math.max(260, Math.floor(rect.height || 420))};
  }

  function fitView() {
    const {w, h: ch} = canvasSize();
    view = G.fitTransform(nodes, w, ch);
    state.view = view;
    schedulePaint();
  }

  function zoomBy(factor, anchorX = null, anchorY = null) {
    const {w, h: ch} = canvasSize();
    if (!view) view = G.fitTransform(nodes, w, ch);
    const ax = anchorX ?? w * 0.5;
    const ay = anchorY ?? ch * 0.5;
    const before = G.screenToWorld(ax, ay, view, w, ch);
    const nextScale = Math.max(0.12, Math.min(6, view.scale * factor));
    view = {
      cx: before.x - (ax - w * 0.5) / nextScale,
      cy: before.y - (ay - ch * 0.5) / nextScale,
      scale: nextScale,
    };
    state.view = view;
    schedulePaint();
  }

  function showTooltip(node, sx, sy, w, ch) {
    if (!node) {
      tooltip.hidden = true;
      return;
    }
    const meta = G.KINDS[node.kind] || {singular: node.kind};
    const badges = [
      h("span", {class: "pill"}, meta.singular),
      node.orphan ? status("Unlinked", "warn") : status(node.degree + (node.degree === 1 ? " link" : " links")),
    ];
    if (node.stale) badges.push(status("Stale", "bad"));
    if (node.unbacked) badges.push(status("Unbacked", "warn"));
    if (node.open_obligations > 0) badges.push(status(node.open_obligations + " open", "warn"));
    tooltip.replaceChildren(h("strong", {}, node.title), row(...badges));
    tooltip.hidden = false;
    const tx = Math.min(Math.max(8, sx + 12), Math.max(8, w - 220));
    const ty = Math.min(Math.max(8, sy + 12), Math.max(8, ch - 72));
    tooltip.style.transform = "translate(" + Math.round(tx) + "px," + Math.round(ty) + "px)";
  }

  function paint() {
    rafPending = false;
    if (!canvas.isConnected) return;
    const {w, h: ch} = canvasSize();
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(ch * dpr)) {
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(ch * dpr);
    }
    if (!view) {
      view = G.fitTransform(nodes, w, ch);
      state.view = view;
    }
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    const colors = themeColors();
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, ch);

    const needle = (state.query || "").trim().toLowerCase();
    const hoverNeighbors = hovered ? (adj.get(hovered.id) || new Set()) : null;

    // Edges.
    for (const e of edges) {
      const a = nodeById.get(e.source);
      const b = nodeById.get(e.target);
      if (!a || !b) continue;
      const pa = G.worldToScreen(a.x, a.y, view, w, ch);
      const pb = G.worldToScreen(b.x, b.y, view, w, ch);
      if ((pa.x < -40 && pb.x < -40) || (pa.x > w + 40 && pb.x > w + 40) ||
          (pa.y < -40 && pb.y < -40) || (pa.y > ch + 40 && pb.y > ch + 40)) continue;
      const isHoverEdge = hovered && (e.source === hovered.id || e.target === hovered.id);
      ctx.beginPath();
      ctx.moveTo(pa.x, pa.y);
      ctx.lineTo(pb.x, pb.y);
      ctx.setLineDash(e.kind === "stale_dependency" ? [4, 3] : []);
      if (e.kind === "stale_dependency" || e.kind === "contradicts") ctx.strokeStyle = colors.bad;
      else if (e.kind === "supports") ctx.strokeStyle = colors.good;
      else if (e.kind === "cites") ctx.strokeStyle = colors.accent;
      else ctx.strokeStyle = isHoverEdge ? colors.ink : colors.line;
      ctx.lineWidth = isHoverEdge ? 1.8 : e.kind === "stale_dependency" ? 1.4 : 1;
      ctx.globalAlpha = hovered ? (isHoverEdge ? 0.92 : 0.14) : (e.kind === "stale_dependency" ? 0.85 : 0.62);
      ctx.stroke();
    }
    ctx.setLineDash([]);

    // Nodes.
    const most = nodes.length <= G.LARGE_GRAPH || view.scale >= G.CLOSE || needle ? Infinity : G.NAMES_WHEN_WHOLE;
    ctx.font = "500 11px -apple-system,BlinkMacSystemFont,sans-serif";
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    const wanted = [], marks = [];
    for (const n of nodes) {
      const p = G.worldToScreen(n.x, n.y, view, w, ch);
      if (p.x < -30 || p.x > w + 30 || p.y < -30 || p.y > ch + 30) continue;
      const r = G.nodeRadius(n) * Math.max(0.55, Math.min(1.45, Math.sqrt(view.scale)));
      marks.push({id: n.id, x: p.x, y: p.y, r});
      const matchesQuery = !needle || n.title.toLowerCase().includes(needle) || n.kind.includes(needle);
      const isHover = hovered && hovered.id === n.id;
      const isNeighbor = hoverNeighbors && hoverNeighbors.has(n.id);
      const isFocused = state.focusNodeId === n.id || currentSelectionId === n.id;
      let alpha = matchesQuery ? 0.96 : 0.16;
      if (hovered && !isHover && !isNeighbor) alpha *= 0.28;
      ctx.globalAlpha = alpha;
      ctx.beginPath();
      ctx.arc(p.x, p.y, r, 0, Math.PI * 2);
      ctx.fillStyle = colors.kinds[n.kind] || colors.accent;
      ctx.fill();
      if (n.stale) {
        ctx.beginPath();
        ctx.arc(p.x, p.y, r + 2.5, 0, Math.PI * 2);
        ctx.strokeStyle = colors.bad;
        ctx.lineWidth = 1.6;
        ctx.stroke();
      } else if (isFocused || isHover) {
        ctx.beginPath();
        ctx.arc(p.x, p.y, r + 2.5, 0, Math.PI * 2);
        ctx.strokeStyle = colors.focus;
        ctx.lineWidth = 1.8;
        ctx.stroke();
      }
      if (n.open_obligations > 0) {
        ctx.beginPath();
        ctx.arc(p.x + r * 0.72, p.y - r * 0.72, 2.6, 0, Math.PI * 2);
        ctx.fillStyle = colors.warn;
        ctx.fill();
      }
      if (isHover || isFocused || isNeighbor || matchesQuery) {
        const title = NotebookMath.line(n.title), label = title.length > 26 ? title.slice(0, 25) + "…" : title;
        wanted.push({id: n.id, text: label, x: p.x, y: p.y, r, alpha, always: isHover || isFocused, rank: isHover ? 1e6 : isFocused ? 1e5 : n.degree || 0});
      }
    }
    wanted.sort((a, b) => b.rank - a.rank);
    ctx.fillStyle = colors.ink;
    for (const label of G.placeLabels(wanted, marks, {width: w, height: ch}, most, text => ctx.measureText(text).width)) {
      ctx.globalAlpha = label.alpha;
      ctx.fillText(label.text, label.x, label.y);
    }
    ctx.globalAlpha = 1;
  }

  function schedulePaint() {
    if (rafPending) return;
    rafPending = true;
    requestAnimationFrame(paint);
  }

  async function openNode(node, openBeside) {
    const target = G.navigateTarget(node, openBeside);
    if (!target) return;
    if (target.method === "navigate") return navigate(...target.args);
    if (target.method === "beside") return beside(...target.args);
    if (target.method === "show") return show(...target.args);
    if (target.method === "focusThread") return focusThread(...target.args);
  }

  canvas.addEventListener("pointerdown", ev => {
    if (ev.button !== 0) return;
    const {w, h: ch} = canvasSize();
    if (!view) view = G.fitTransform(nodes, w, ch);
    dragging = true;
    dragMoved = 0;
    dragStart = {x: ev.clientX, y: ev.clientY};
    dragOrigin = {cx: view.cx, cy: view.cy};
    canvas.setPointerCapture?.(ev.pointerId);
  });

  canvas.addEventListener("pointermove", ev => {
    const rect = canvas.getBoundingClientRect();
    const sx = ev.clientX - rect.left;
    const sy = ev.clientY - rect.top;
    const {w, h: ch} = canvasSize();
    if (!view) view = G.fitTransform(nodes, w, ch);
    if (dragging && dragStart && dragOrigin) {
      const dx = ev.clientX - dragStart.x;
      const dy = ev.clientY - dragStart.y;
      dragMoved = Math.max(dragMoved, Math.hypot(dx, dy));
      view = {cx: dragOrigin.cx - dx / view.scale, cy: dragOrigin.cy - dy / view.scale, scale: view.scale};
      state.view = view;
      tooltip.hidden = true;
      schedulePaint();
      return;
    }
    const world = G.screenToWorld(sx, sy, view, w, ch);
    const hit = G.hitTest(nodes, world.x, world.y, view.scale);
    if (hit !== hovered) {
      hovered = hit;
      canvas.classList.toggle("pointer", !!hit);
      schedulePaint();
    }
    showTooltip(hit, sx, sy, w, ch);
  });

  canvas.addEventListener("pointerup", ev => {
    if (!dragging) return;
    dragging = false;
    if (dragMoved < 5) {
      const rect = canvas.getBoundingClientRect();
      const {w, h: ch} = canvasSize();
      const world = G.screenToWorld(ev.clientX - rect.left, ev.clientY - rect.top, view, w, ch);
      const hit = G.hitTest(nodes, world.x, world.y, view.scale);
      if (hit) {
        if (ev.altKey) {
          state.focusNodeId = hit.id;
          state.view = null;
          void ui.action(() => refresh());
        } else {
          void ui.action(() => openNode(hit, ev.shiftKey));
        }
      }
    }
  });

  canvas.addEventListener("dblclick", ev => {
    const rect = canvas.getBoundingClientRect();
    const {w, h: ch} = canvasSize();
    if (!view) return;
    const world = G.screenToWorld(ev.clientX - rect.left, ev.clientY - rect.top, view, w, ch);
    const hit = G.hitTest(nodes, world.x, world.y, view.scale);
    if (!hit) return;
    state.focusNodeId = hit.id;
    state.view = null;
    void ui.action(() => refresh());
  });

  canvas.addEventListener("pointerleave", () => {
    dragging = false;
    hovered = null;
    tooltip.hidden = true;
    schedulePaint();
  });

  // Arrows walk the objects from left to right, Return opens one, Escape lets go.
  canvas.addEventListener("keydown", ev => {
    if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
    const {w, h: ch} = canvasSize();
    const step = {ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1}[ev.key];
    if (step) {
      const needle = (state.query || "").trim().toLowerCase();
      const order = nodes.filter(n => !needle || n.title.toLowerCase().includes(needle)).sort((a, b) => a.x - b.x || a.y - b.y);
      if (!order.length) return;
      const at = hovered ? order.indexOf(hovered) : -1;
      hovered = order[at < 0 ? (step > 0 ? 0 : order.length - 1) : (at + step + order.length) % order.length];
      let point = G.worldToScreen(hovered.x, hovered.y, view, w, ch);
      if (point.x < 12 || point.y < 12 || point.x > w - 12 || point.y > ch - 12) {
        view = {...view, cx: hovered.x, cy: hovered.y};
        state.view = view;
        point = G.worldToScreen(hovered.x, hovered.y, view, w, ch);
      }
      showTooltip(hovered, point.x, point.y, w, ch);
      schedulePaint();
    } else if (ev.key === "Enter" && hovered) {
      void ui.action(() => openNode(hovered, ev.shiftKey));
    } else if (ev.key === "Escape" && hovered) {
      hovered = null;
      tooltip.hidden = true;
      schedulePaint();
    } else if (ev.key === "+" || ev.key === "=") zoomBy(1.28);
    else if (ev.key === "-") zoomBy(0.78);
    else return;
    ev.preventDefault();
  });

  canvas.addEventListener("wheel", ev => {
    ev.preventDefault();
    const rect = canvas.getBoundingClientRect();
    const factor = ev.deltaY < 0 ? 1.14 : 0.88;
    zoomBy(factor, ev.clientX - rect.left, ev.clientY - rect.top);
  }, {passive: false});

  ui.onMount(() => {
    schedulePaint();
    // The canvas holds colours, not names of colours, so it is drawn again when the Mac turns dark.
    const scheme = window.matchMedia?.("(prefers-color-scheme:dark)");
    const recolour = () => {
      if (stage.isConnected) schedulePaint();
      else scheme.removeEventListener("change", recolour);
    };
    scheme?.addEventListener("change", recolour);
    if (mentionedPageId) void ui.action(loadMentions);
    if (typeof ResizeObserver === "function") {
      const observer = new ResizeObserver(() => {
        if (!stage.isConnected) {
          observer.disconnect();
          return;
        }
        schedulePaint();
      });
      observer.observe(stage);
    }
  });
});
