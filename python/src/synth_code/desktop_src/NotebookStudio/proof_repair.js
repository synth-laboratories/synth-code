// A question to an agent about a Lean declaration or about the error of its check. The service
// supplies the text: the page names the declaration or the error and never quotes it itself.
const NotebookProofAsk = {
  async declaration({call, ask}, {file, name, source_digest}, summary, notes) {
    const context = await call("theory/question", {file, name, ...(source_digest ? {expected_source_digest: source_digest} : {})});
    return ask({...context, filters: {
      ...context.filters,
      axioms: summary?.axioms?.verified ? [...summary.axioms.reported] : [],
      obligations: String(notes || summary?.question_scope?.obligations || "").trim(),
    }});
  },
  async error({call, ask}, receipt, index) {
    return ask(await call("theory/question", {receipt_id: receipt.receipt_id, error: index}), "edit");
  },
  // Each error of a check with its goal under it.
  errors(ui, receipt) {
    const {h, button, row, show, status} = ui;
    return [...(receipt.errors || []).map((error, index) => h("div", {class: "item stack", "aria-label": "Lean error"},
      row(status(error.summary, "bad"),
        error.file ? button(error.file + " · L" + error.line, () => show("source", {path: error.file, line: error.line}), "quiet") : null),
      error.goal ? h("pre", {class: "code", "aria-label": "Goal"}, error.goal) : null,
      error.declaration && receipt.source_state === "current" ?
        row(button("Ask about this error", () => NotebookProofAsk.error(ui, receipt, index))) : null)),
    ...NotebookParts.limited(status, receipt.errors_limited)];
  },
};

// The claims that a proposed edit of a Lean file changes, before and after.
const NotebookClaimChanges = (() => {
  const WORDS = {changed: "Claim changed", definition_changed: "Definition changed", removed: "Removed", unread: "Claim may have changed"};
  return ({h, row, status}, claims) => h("div", {class: "stack", "aria-label": "Changed claims"}, claims.map(claim =>
    h("div", {class: "item stack"},
      row(status(WORDS[claim.effect], "bad"), claim.name ? h("strong", {class: "mono"}, claim.name) : null),
      claim.before ? h("div", {class: "stack"}, h("span", {class: "small muted"}, "Before"), h("pre", {class: "code"}, claim.before)) : null,
      claim.after ? h("div", {class: "stack"}, h("span", {class: "small muted"}, "After"), h("pre", {class: "code"}, claim.after)) : null)));
})();
