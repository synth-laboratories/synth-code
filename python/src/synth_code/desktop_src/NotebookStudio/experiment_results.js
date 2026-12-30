// Several results beside one baseline: a row for each with what was changed, its paired change and
// its interval, or the reason why it has none; then the rows where the results go different ways.
const NotebookExperimentResults = (() => {
  "use strict";

  const { estimate, NO_SPREAD } = NotebookExperimentAnswer;
  const { scoreText } = NotebookExperimentOutputs;
  const DIGEST = /^(sha256:)?[0-9a-f]{64}$/;
  const FIRST_ROWS = 24, SETTING = 24;
  const signed = (value, text) => value > 0 && Number(text) !== 0 ? "+" + text : text;
  const splitText = item => item.held_out === "held_out" ? "Held out" : item.split || "Not declared";
  const settingText = value => value === undefined || value === null ? "—" : value === true ? "Yes" : value === false ? "No"
    : DIGEST.test(value) ? value.replace("sha256:", "").slice(0, 8) : typeof value === "object" ? JSON.stringify(value) : String(value);

  function settingCell(h, value) {
    const text = settingText(value);
    return h("td", text.length > SETTING ? { title: text } : {}, text.length > SETTING ? text.slice(0, SETTING) + "…" : text);
  }

  // Read retained comparisons as well as new ones. Old zero-width intervals convey no uncertainty.
  function intervalText(item, shown) {
    const band = item.interval;
    return band && band.lower < band.upper ? shown.write(band.lower) + " to " + shown.write(band.upper) : null;
  }

  function resultRow(h, item, name, settings) {
    const start = [h("td", {}, name), ...settings];
    if (item.refusal) return h("tr", {}, ...start, h("td", { colspan: 4, class: "muted" }, item.refusal.detail));
    const shown = estimate(item);
    return h("tr", {}, ...start,
      h("td", {}, shown.error ? shown.mean + " ± " + shown.error : shown.mean),
      h("td", {}, intervalText(item, shown) ?? (item.standard_error === 0 ? "No interval" : "—")),
      h("td", {}, String(item.pairs)), h("td", {}, splitText(item)));
  }

  function disagreements(comparison, { h, status }, name) {
    const rows = comparison.disagreements, compared = comparison.results.filter(item => !item.refusal);
    if (compared.length < 2) return null;
    if (!rows.length) return status("No row where the results disagree");
    const score = scoreText(rows.flatMap(item => Object.values(item.deltas)));
    return h("div", { class: "stack" },
      h("div", { class: "score-table" }, h("table", {},
        h("thead", {}, h("tr", {}, h("th", { scope: "col" }, "Results disagree"),
          ...compared.map(item => h("th", { scope: "col", title: item.action_id }, name(item.action_id))))),
        h("tbody", {}, ...rows.slice(0, FIRST_ROWS).map(item => h("tr", {}, h("td", {}, item.trial_id),
          ...compared.map(({ action_id: id }) => h("td", {}, signed(item.deltas[id], score(item.deltas[id]))))))))),
      rows.length > FIRST_ROWS ? status(`First ${FIRST_ROWS} of ${rows.length}`) : null);
  }

  // `name` gives the short name of a result.
  function view(comparison, ui, name) {
    const { h } = ui;
    const changed = comparison.parameter_diff.changed_params;
    const settings = id => changed.map(({ values }) => settingCell(h, values[id]));
    const baseline = comparison.baseline_action_id;
    return h("div", { class: "stack" },
      h("div", { class: "score-table whole" }, h("table", {},
        h("thead", {}, h("tr", {}, ...["Result", ...changed.map(item => item.key), "Mean Δ ± SE", comparison.comparable_results > 1 ? "95% interval, each" : "95% interval", "Pairs", "Split"]
          .map(label => h("th", { scope: "col" }, label)))),
        h("tbody", {},
          h("tr", {}, h("td", {}, name(baseline)), ...settings(baseline), h("td", { colspan: 4 }, "Baseline")),
          ...comparison.results.map(item => resultRow(h, item, name(item.action_id), settings(item.action_id)))))),
      disagreements(comparison, ui, name));
  }

  // One line for each result, for a message to an agent.
  function lines(comparison) {
    return comparison.results.map(item => {
      if (item.refusal) return `Result ${item.action_id} · not comparable · ${item.refusal.detail}`;
      const shown = estimate(item);
      const interval = intervalText(item, shown);
      return "Result " + [item.action_id, "mean Δ " + shown.mean + (shown.error ? " ± " + shown.error + " SE" : ""),
        interval ? "95% interval " + interval : item.standard_error === 0 ? NO_SPREAD : null,
        interval && item.interval.method === "paired_t" ? "paired t" : null,
        item.pairs + (item.pairs === 1 ? " pair" : " pairs"), item.split || "split not declared"].filter(Boolean).join(" · ");
    }).join("\n");
  }

  return { lines, view };
})();
if (typeof globalThis !== "undefined") globalThis.NotebookExperimentResults = NotebookExperimentResults;
