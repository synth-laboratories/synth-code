"use strict";

// §6.2 — Collapsible inline discussion cards beneath Notebook outline blocks.
// Single source of truth: delegates directly to durable threads/review/ask RPCs.
const NotebookInlineDiscussion = (() => {
  const STATUS_META = {
    needs_you: { label: "Needs you", tone: "warn" },
    running: { label: "Running", tone: "good" },
    queued: { label: "Queued", tone: "" },
    idle: { label: "Active", tone: "" },
  };

  function statusMeta(status) {
    return STATUS_META[String(status || "idle")] || STATUS_META.idle;
  }

  function formatTurnCount(count) {
    const n = Number.isInteger(count) && count >= 0 ? count : 0;
    return n === 1 ? "1 turn" : n + " turns";
  }

  function buildForkParams(summary, block, revision) {
    const title = ("Branch · " + String(summary.title || "Discussion")).slice(0, 220);
    if (summary.latest_completed_turn_id) {
      return {
        thread_id: summary.thread_id,
        turn_id: summary.latest_completed_turn_id,
        title,
      };
    }
    return {
      thread_id: summary.thread_id,
      selection: {
        kind: "block",
        target_id: block.id,
        revision: String(revision || ""),
        excerpt: String(block.text || summary.title || ""),
      },
      title,
    };
  }

  function buildActionPlan(kind, summary, block, revision) {
    if (kind === "inspect_references") {
      return {
        panel: "ask",
        patch: {
          thread_id: summary.thread_id,
          contextDrawerOpen: true,
          focusTurn: summary.latest_turn_id || null,
        },
      };
    }
    if (kind === "review_edit") {
      return {
        panel: "review",
        patch: {
          promotion: null,
          proposal_id: summary.latest_proposal_id,
          blockScope: {
            target_id: block.id,
            revision: String(revision || ""),
            excerpt: String(block.text || ""),
          },
        },
      };
    }
    if (kind === "open_agents") {
      return { thread_id: summary.thread_id, mode: "agents" };
    }
    if (kind === "fork") {
      return { rpc: "threads/fork", params: buildForkParams(summary, block, revision) };
    }
    throw new Error("unsupported_inline_action:" + String(kind));
  }

  async function executeAction(kind, summary, block, opts = {}) {
    const plan = buildActionPlan(kind, summary, block, opts.revision);
    if (kind === "inspect_references" || kind === "review_edit") {
      if (typeof opts.show === "function") return opts.show(plan.panel, plan.patch);
      return plan;
    }
    if (kind === "open_agents") {
      if (typeof opts.focusThread === "function") await opts.focusThread(plan.thread_id);
      if (typeof opts.switchMode === "function") return opts.switchMode(plan.mode);
      if (typeof opts.show === "function") return opts.show("ask", { thread_id: plan.thread_id });
      return plan;
    }
    if (kind === "fork") {
      if (typeof opts.call !== "function") return null;
      const created = await opts.call(plan.rpc, plan.params);
      const nextId = created?.thread?.id || null;
      if (typeof opts.onForked === "function") await opts.onForked(nextId, created);
      if (nextId) {
        if (typeof opts.focusThread === "function") await opts.focusThread(nextId);
        if (typeof opts.show === "function") await opts.show("ask", { thread_id: nextId });
      }
      return created;
    }
    return null;
  }

  function renderCard(h, block, summary, opts = {}) {
    let collapsed = Boolean(opts.collapsedIds && opts.collapsedIds.has(summary.thread_id));
    const meta = statusMeta(summary.status);
    const pendingProposals = Number(summary.pending_proposal_count || 0);
    const hasProposal = pendingProposals > 0 && Boolean(summary.latest_proposal_id);
    const run = typeof opts.action === "function" ? opts.action : fn => Promise.resolve().then(fn);

    const makeBtn = (label, actionName, className, handler) => {
      const btn = h("button", {
        type: "button",
        class: className,
        "data-disc-action": actionName,
      }, label);
      btn.addEventListener("click", ev => {
        if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
        if (btn.disabled || btn.getAttribute("aria-busy") === "true") return;
        btn.setAttribute("aria-busy", "true");
        Promise.resolve(run(handler)).finally(() => {
          if (typeof btn.removeAttribute === "function") btn.removeAttribute("aria-busy");
          else btn.setAttribute("aria-busy", "false");
        });
      });
      return btn;
    };

    const toggleBtn = h("button", {
      type: "button",
      class: "outline-disc-toggle quiet",
      "aria-expanded": String(!collapsed),
      "aria-label": collapsed ? "Expand" : "Collapse",
      "data-disc-toggle": summary.thread_id,
    }, collapsed ? "▸" : "▾");

    const head = h("div", { class: "row outline-disc-head" },
      toggleBtn,
      h("span", { class: "outline-disc-title" }, NotebookMath.brief(h, summary.title || "Discussion")),
      h("span", {
        class: "pill outline-disc-badge" + (meta.tone ? " " + meta.tone : ""),
        "data-disc-status": String(summary.status || "idle"),
      }, meta.label),
      summary.paused ? h("span", { class: "pill off outline-disc-paused" }, "Paused") : null,
      h("span", { class: "muted small outline-disc-turns" }, formatTurnCount(summary.turn_count))
    );

    const excerpt = typeof summary.latest_agent_excerpt === "string"
      ? summary.latest_agent_excerpt.trim() : "";
    const excerptNode = excerpt
      ? h("div", { class: "outline-disc-excerpt" },
        h("span", { class: "outline-disc-speaker" }, "Agent"),
        h("span", { class: "outline-disc-text" }, NotebookMath.brief(h, excerpt)))
      : null;

    const refCount = Number(summary.reference_count || 0);
    const refLabel = refCount > 0 ? "Inspect references (" + refCount + ")" : "Inspect references";
    const primaryAction = hasProposal
      ? makeBtn(
        pendingProposals > 1 ? "Review proposed edits (" + pendingProposals + ")" : "Review proposed edit",
        "review_edit",
        "primary outline-disc-btn",
        () => executeAction("review_edit", summary, block, opts)
      )
      : makeBtn(
        "Open in Agents",
        "open_agents",
        "quiet outline-disc-btn",
        () => executeAction("open_agents", summary, block, opts)
      );

    const actions = h("div", { class: "row outline-disc-actions" },
      makeBtn(
        refLabel,
        "inspect_references",
        "quiet outline-disc-btn",
        () => executeAction("inspect_references", summary, block, opts)
      ),
      makeBtn(
        "Fork",
        "fork",
        "quiet outline-disc-btn",
        () => executeAction("fork", summary, block, opts)
      ),
      primaryAction
    );

    const body = h("div", { class: "outline-disc-body", hidden: collapsed }, excerptNode, actions);
    const card = h("div", {
      class: "outline-disc-card" + (collapsed ? " is-collapsed" : ""),
      "data-thread-id": summary.thread_id,
      "data-block-id": block.id,
    }, head, body);

    toggleBtn.addEventListener("click", ev => {
      if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
      collapsed = !collapsed;
      body.hidden = collapsed;
      toggleBtn.textContent = collapsed ? "▸" : "▾";
      toggleBtn.setAttribute("aria-expanded", String(!collapsed));
      toggleBtn.setAttribute("aria-label", collapsed ? "Expand" : "Collapse");
      if (collapsed) card.classList.add("is-collapsed");
      else card.classList.remove("is-collapsed");
      if (typeof opts.onToggleCollapse === "function") {
        opts.onToggleCollapse(summary.thread_id, collapsed);
      }
    });

    card.addEventListener("click", ev => {
      if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
    });
    return card;
  }

  function renderBlockDiscussions(h, block, summaries, opts = {}) {
    if (!Array.isArray(summaries) || !summaries.length) return null;
    const cards = summaries.map(summary => renderCard(h, block, summary, opts));
    const region = h("div", {
      class: "outline-inline-discussions",
      role: "region",
      "aria-label": "Inline discussions",
      "data-block-id": block.id,
    }, ...cards);
    region.style.marginLeft = Math.min(Number(block.depth || 0), 8) * 18 + 26 + "px";
    return region;
  }

  return {
    STATUS_META,
    statusMeta,
    formatTurnCount,
    buildForkParams,
    buildActionPlan,
    executeAction,
    renderCard,
    renderBlockDiscussions,
  };
})();

if (typeof globalThis !== "undefined") {
  globalThis.NotebookInlineDiscussion = NotebookInlineDiscussion;
}
