"use strict";

// Structured Decision Cards for Needs You.
const NotebookDecisionCards = (() => {
  const INPUT_TAGS = new Set(["INPUT", "TEXTAREA", "SELECT"]);
  const DIGEST_RE = /^[0-9a-f]{64}$/;
  const MAX_DIFF_LINES = 60;
  const SEVERITY_META = {
    critical: { label: "Critical", tone: "bad" },
    high: { label: "High", tone: "warn" },
    medium: { label: "Medium", tone: "warn" },
    info: { label: "Info", tone: "" },
  };

  function severityInfo(severity) {
    return SEVERITY_META[severity] || SEVERITY_META.info;
  }

  function formatFactValue(value) {
    const text = String(value ?? "").trim();
    if (!text) return "";
    return DIGEST_RE.test(text) ? text.slice(0, 12) : text;
  }

  function formatStatusLabel(card, ui) {
    const raw = String(card?.status_label || "").trim();
    if (!raw) return "";
    if (raw.startsWith("Failed · ") && typeof ui?.reason === "function") {
      return "Failed · " + ui.reason(raw.slice(9).replaceAll(" ", "_"));
    }
    return raw.charAt(0).toUpperCase() + raw.slice(1);
  }

  function statusTone(card) {
    const label = String(card?.status_label || "");
    if (card?.kind === "chautauqua_drift" || label.startsWith("Failed")) return "bad";
    if (card?.severity === "critical") return "bad";
    if (card?.severity === "high" || card?.severity === "medium") return "warn";
    return "";
  }

  function buttonStyle(style) {
    if (style === "primary") return "primary";
    if (style === "danger") return "danger";
    return "";
  }

  function nextIndex(currentIndex, key, count) {
    if (!count || count < 1) return null;
    if (key === "j" || key === "ArrowDown") {
      return currentIndex < 0 ? 0 : (currentIndex + 1) % count;
    }
    if (key === "k" || key === "ArrowUp") {
      return currentIndex < 0 ? count - 1 : (currentIndex - 1 + count) % count;
    }
    return null;
  }

  function isEditableTarget(target) {
    if (!target) return false;
    const tag = String(target.tagName || "").toUpperCase();
    return INPUT_TAGS.has(tag) || Boolean(target.isContentEditable);
  }

  function renderDiff(h, diffText, defaultOpen) {
    const raw = String(diffText || "").trimEnd();
    if (!raw) return null;
    const lines = raw.split("\n");
    const bounded = lines.length > MAX_DIFF_LINES
      ? [...lines.slice(0, MAX_DIFF_LINES), "…"]
      : lines;
    const pre = h(
      "pre",
      { class: "code git-diff decision-diff", "aria-label": "Diff preview" },
      ...bounded.map(line => {
        const cls = line.startsWith("+") && !line.startsWith("+++")
          ? "plus"
          : line.startsWith("-") && !line.startsWith("---")
            ? "minus"
            : line.startsWith("@@")
              ? "hunk"
              : "";
        return h("span", cls ? { class: cls } : {}, line);
      })
    );
    return h(
      "details",
      { class: "decision-diff-wrap", open: Boolean(defaultOpen) },
      h("summary", {}, "Diff"),
      pre
    );
  }

  async function inspectCard(ui, card, opts) {
    if (!card) return;
    const target = card.target || {};
    const params = target.params || {};
    if (card.project_id && ui.project?.id && card.project_id !== ui.project.id) {
      if (params.thread_id && typeof opts?.recentThread === "function") {
        return opts.recentThread(card.project_id, params.thread_id);
      }
      if (typeof opts?.recentInbox === "function") {
        return opts.recentInbox(card.project_id);
      }
    }
    if (target.panel === "inbox" && params.thread_id && typeof opts?.openThread === "function") {
      return opts.openThread(params.thread_id);
    }
    if (target.panel && typeof ui.show === "function") {
      return ui.show(target.panel, params);
    }
  }

  async function executeAction(ui, card, action, opts) {
    if (!action) return;
    const params = { ...(action.rpc_params || {}) };
    if (action.rpc_method === "ui/show") {
      return ui.show(
        params.panel || card.target?.panel || "inbox",
        params.patch || card.target?.params || {}
      );
    }
    if (action.rpc_method === "ui/open_thread") {
      if (typeof opts?.openThread === "function") {
        return opts.openThread(params.thread_id);
      }
      return ui.show("ask", { thread_id: params.thread_id, focusTurn: params.turn_id });
    }
    if (action.rpc_method === "ui/recent_thread") {
      if (typeof opts?.recentThread === "function") {
        return opts.recentThread(params.project_id, params.thread_id);
      }
      return;
    }
    if (action.requires_digest && !params.expected_digest) {
      params.expected_digest = action.requires_digest;
    }
    await ui.call(action.rpc_method, params);
    if (typeof ui.changed === "function") {
      await ui.changed();
    } else if (typeof ui.refresh === "function") {
      await ui.refresh();
    }
  }

  function renderCard(ui, card, opts, selected) {
    const { h, row, status, button } = ui;
    const sev = severityInfo(card.severity);
    const keyBadge = typeof opts?.quickKey === "function" ? opts.quickKey(card.id) : null;
    const statusText = formatStatusLabel(card, ui);
    const facts = (Array.isArray(card.summary_facts) ? card.summary_facts : [])
      .map(fact => {
        const label = String(fact?.label || "").trim();
        const full = String(fact?.value ?? "").trim();
        const shown = formatFactValue(full);
        if (!label || !shown) return null;
        return h(
          "span",
          { class: "decision-fact", title: full !== shown ? full : undefined },
          h("span", { class: "decision-fact-key" }, label),
          h("span", { class: "decision-fact-val" }, shown)
        );
      })
      .filter(Boolean);
    const diffNode = renderDiff(h, card.diff_preview, card.kind === "chautauqua_drift");
    const actionButtons = (Array.isArray(card.actions) ? card.actions : []).map(act => {
      const btn = button(
        act.label,
        () => executeAction(ui, card, act, opts),
        buttonStyle(act.style)
      );
      btn.setAttribute("data-action-id", act.id);
      return btn;
    });
    return h(
      "article",
      {
        class: "decision-card" + (selected ? " selected" : ""),
        role: "listitem",
        tabindex: "0",
        "data-card-id": card.id,
        "data-card-kind": card.kind,
        "data-severity": card.severity,
        "aria-label": card.title,
      },
      h(
        "div",
        { class: "row decision-card-head" },
        keyBadge,
        status(sev.label, sev.tone),
        statusText ? status(statusText, statusTone(card)) : null
      ),
      h("div", { class: "decision-card-title" }, card.title),
      card.subject && card.subject !== card.title
        ? h("strong", { class: "decision-card-subject" }, card.subject)
        : null,
      facts.length ? h("div", { class: "decision-card-facts" }, ...facts) : null,
      diffNode,
      actionButtons.length
        ? h("div", { class: "row decision-card-actions" }, ...actionButtons)
        : null
    );
  }

  function render(ui, cards, opts = {}) {
    if (!Array.isArray(cards) || cards.length === 0) return null;
    const { h, state } = ui;
    const selectedId = state?.selectedCardId || null;
    const cardNodes = cards.map(card => renderCard(ui, card, opts, card.id === selectedId));
    const list = h(
      "div",
      { class: "decision-cards", role: "list", "aria-label": "Decision cards" },
      ...cardNodes
    );
    if (typeof list.addEventListener === "function") {
      list.addEventListener("keydown", ev => {
        if (!ev || ev.isComposing || ev.metaKey || ev.ctrlKey || ev.altKey) return;
        if (isEditableTarget(ev.target)) return;
        const currentEl = ev.target?.closest?.(".decision-card");
        const currentIdx = currentEl ? cardNodes.indexOf(currentEl) : -1;
        const next = nextIndex(currentIdx, ev.key, cardNodes.length);
        if (next !== null) {
          ev.preventDefault();
          cardNodes.forEach((node, idx) => node.classList?.toggle?.("selected", idx === next));
          if (state) state.selectedCardId = cards[next].id;
          cardNodes[next].focus?.();
          return;
        }
        if (ev.key === "Enter" && ev.target === currentEl && currentIdx >= 0) {
          ev.preventDefault();
          const run = () => inspectCard(ui, cards[currentIdx], opts);
          if (typeof ui.action === "function") void ui.action(run);
          else void run();
        }
      });
    }
    return list;
  }

  return {
    SEVERITY_META,
    buttonStyle,
    executeAction,
    formatFactValue,
    formatStatusLabel,
    inspectCard,
    nextIndex,
    render,
    renderDiff,
  };
})();

if (typeof globalThis !== "undefined") {
  globalThis.NotebookDecisionCards = NotebookDecisionCards;
}
