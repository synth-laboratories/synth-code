// The witness of a theorem: a declaration that shows its assumptions can hold together. The check compares the two.
const NotebookWitness = {
  theorems: links => links.filter(link => link.role !== "witness" && ["theorem", "lemma"].includes(link.kind)),
  key: ({file, name}) => file + "#" + name,

  // The theorem that the next witness link names. With one theorem on the claim there is nothing to choose.
  chosen(state, links) {
    const theorems = this.theorems(links);
    return theorems.find(link => this.key(link) === state.witnessOf) ?? (theorems.length === 1 ? theorems[0] : null);
  },
  picker({h, field, select}, state, links) {
    const theorems = this.theorems(links), chosen = this.chosen(state, links);
    return field("Witness of", select([["", "No theorem"], ...theorems.map(link => [this.key(link), link.name])],
      chosen ? this.key(chosen) : "", value => { state.witnessOf = value; }));
  },
  link(state, links) {
    const theorem = (state.role === "witness") ? this.chosen(state, links) : null;
    return theorem ? {witness_of: {file: theorem.file, name: theorem.name}} : {};
  },

  WORDS: {hypotheses: "Hypotheses", domain: "Domain may be empty", contradiction: "Assumptions contradict", unread: "Not read"},
  // What the checked theorem assumes, and the statement that a witness of it must prove.
  shown(ui, receipt) {
    const {h, button, row, status} = ui, {state, statement} = receipt.assumptions, word = this.WORDS[state];
    if (!word) return null;
    return NotebookParts.part(ui, "assumptions", "Assumptions", word,
      statement ? h("pre", {class: "code", "aria-label": "Witness statement"}, statement) : status(word, "warn"),
      statement && state !== "contradiction" && receipt.source_state === "current" ? row(button("Ask for a witness", async () =>
        ui.ask(await ui.call("theory/question", {receipt_id: receipt.receipt_id, witness: true})))) : null);
  },
};
