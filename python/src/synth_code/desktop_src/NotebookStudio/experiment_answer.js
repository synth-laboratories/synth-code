// The answer of a saved comparison: the mean change with its interval, a drawing of every paired
// difference, the counts, then the rows.
const NotebookExperimentAnswer = (() => {
  "use strict";

  const { costText, elapsedText, scoreText } = NotebookExperimentOutputs;
  const FIRST_ROWS = 8, SMALL_TABLE = 64, PAGE_ROWS = 24, DOT_LIMIT = 128;
  const NORMAL_95 = 1.96;
  const NO_SPREAD = "Same difference in every pair · no interval";
  // Pixels: a dot, the tallest pile of dots, the axis above the interval and the numbers.
  const DOT = 6, STACK = 72, AXIS = 38, BINS = 40;
  const finite = value => typeof value === "number" && Number.isFinite(value);
  const exact = value => finite(value)
    ? new Intl.NumberFormat(undefined, { maximumSignificantDigits: 6 }).format(value).replace("-", "−") : "—";
  const signed = (value, text) => value > 0 && Number(text) !== 0 ? "+" + text : text;
  const sentence = value => { const text = String(value).replaceAll("_", " "); return text.charAt(0).toUpperCase() + text.slice(1); };
  const plural = (count, one, many) => count + " " + (count === 1 ? one : many);

  // The standard error decides the decimals: one of its digits is known, two when it starts with 1.
  function decimals(error) {
    const power = Math.floor(Math.log10(error));
    return Math.max(0, Math.min(8, (error / 10 ** power < 1.95 ? 1 : 0) - power));
  }
  const fixed = (value, places) => {
    const text = value.toFixed(places);
    return (Number(text) === 0 ? text.replace("-", "") : text).replace("-", "−");
  };

  // The mean of a comparison as text. `write` gives any other value of it the same decimals.
  function estimate(c) {
    const mean = c.mean_delta ?? c.reported_held_out?.mean_delta;
    if (!finite(mean)) return null;
    const measured = finite(c.standard_error) && c.standard_error > 0, interval = intervalOf(c);
    const spread = measured ? c.standard_error : interval ? (interval.upper - interval.lower) / (2 * NORMAL_95) : 0;
    const write = spread > 0 ? value => fixed(value, decimals(spread)) : scoreText([mean]);
    return { value: mean, mean: signed(mean, write(mean)), error: measured ? write(c.standard_error) : null, write };
  }

  // Prefer the evaluator’s interval, then the paired t interval computed from complete rows. Label a lone SE separately.
  function intervalOf(c) {
    const { lower, upper, method } = c.reported_ci || { lower: c.reported_held_out?.ci_low,
      upper: c.reported_held_out?.ci_high, method: c.reported_held_out?.ci_method };
    if (finite(lower) && finite(upper) && lower < upper)
      return { lower, upper, reported: true, name: /_95_/.test(method) ? "95% interval" : "Interval" };
    // Older snapshots kept a zero-width interval when every difference was the same.
    const t = c.paired_interval;
    if (c.comparison_status === "paired" && c.complete_pairs === c.denominator && c.denominator > 1
        && t?.method === "paired_t" && t.confidence === 0.95 && finite(t.lower) && finite(t.upper)
        && t.lower < t.upper && finite(c.mean_delta) && t.lower <= c.mean_delta && c.mean_delta <= t.upper)
      return { lower: t.lower, upper: t.upper, computed: true, name: "95% paired t interval" };
    if (finite(c.mean_delta) && finite(c.standard_error) && c.standard_error > 0)
      return { lower: c.mean_delta - c.standard_error, upper: c.mean_delta + c.standard_error, reported: false, name: "± 1 SE" };
    return null;
  }

  // In the order they are told: what speaks against a change comes first.
  const DIRECTIONS = {
    loss: { test: item => finite(item.delta) && item.delta < 0, tone: "bad", one: "loss", many: "losses" },
    missing: { test: item => !finite(item.delta), tone: "warn", one: "missing", many: "missing" },
    tie: { test: item => item.delta === 0, tone: "", one: "tie", many: "ties" },
    gain: { test: item => item.delta > 0, tone: "good", one: "gain", many: "gains" },
  };
  const directionOf = item => Object.keys(DIRECTIONS).find(key => DIRECTIONS[key].test(item));
  const said = (direction, count) => plural(count, DIRECTIONS[direction].one, DIRECTIONS[direction].many);
  // The largest loss first, and each other kind in the order of its file.
  function lossesFirst(rows) {
    const place = Object.keys(DIRECTIONS);
    return rows.map((item, index) => ({ item, index, rank: place.indexOf(directionOf(item)) })).sort((a, b) =>
      a.rank - b.rank || (a.rank === 0 ? a.item.delta - b.item.delta : 0) || a.index - b.index).map(({ item }) => item);
  }

  // The number a comparison is known by, the same wherever it is told.
  function headline(h, comparison, ...beside) {
    const shown = estimate(comparison);
    return h("div", { class: "estimate" },
      h("strong", { class: "metric lead", title: [exact(shown.value), shown.error ? exact(comparison.standard_error) : null].filter(Boolean).join(" ± ") }, shown.error ? shown.mean + " ± " + shown.error : shown.mean),
      h("span", { class: "muted small" }, shown.error ? "Mean paired change ± SE" : "Mean paired change"), ...beside);
  }

  // Every paired difference as one dot over the axis, the zero line, then the mean on its interval.
  // Places are percentages, so the drawing follows the width of the panel by itself.
  function pairedChart(h, c, shown, pair, choose) {
    const rows = (c.rows || []).filter(item => finite(item.delta));
    if (rows.length < 2) return null;
    const interval = intervalOf(c);
    const reach = [0, ...rows.map(item => item.delta), ...(interval ? [interval.lower, interval.upper] : [])];
    const low = Math.min(...reach), high = Math.max(...reach);
    if (low === high) return null;
    const at = value => (value - low) / (high - low) * 100;
    const put = (kind, value, bottom, attributes = {}, ...content) => {
      const mark = h("span", { class: kind, ...attributes }, ...content);
      mark.style.left = at(value) + "%"; mark.style.bottom = bottom + "px";
      return mark;
    };
    const stacks = new Map();
    for (const item of rows) {
      const bin = Math.round(at(item.delta) / 100 * BINS);
      // A bin may sit astride zero. Keep ties, gains and losses distinct.
      const key = bin + ":" + directionOf(item);
      if (!stacks.has(key)) stacks.set(key, []);
      stacks.get(key).push(item);
    }
    const tallest = Math.max(...[...stacks.values()].map(items => items.length));
    const dense = rows.length > DOT_LIMIT;
    const step = dense ? STACK / tallest : Math.min(DOT + 1, STACK / tallest);
    const words = [plural(rows.length, "paired difference", "paired differences"), shown ? "mean " + shown.mean : null,
      interval ? `${interval.name} ${shown.write(interval.lower)} to ${shown.write(interval.upper)}` : null].filter(Boolean).join(", ");
    const chart = h("div", { class: "paired-chart", role: "img", "aria-label": words });
    chart.style.height = Math.ceil(AXIS + 6 + tallest * step) + "px";
    chart.append(h("span", { class: "axis" }), put("zero", 0, 14));
    for (const items of stacks.values()) {
      if (dense) {
        const values = items.map(item => item.delta);
        const first = Math.min(...values), last = Math.max(...values);
        const selected = items.some(item => String(item.seed) === pair);
        const range = first === last ? exact(first) : exact(first) + " to " + exact(last);
        const bar = put(`bin ${directionOf(items[0])}${selected ? " chosen" : ""}`, (first + last) / 2, AXIS + 1, {
          title: `Δ ${range} · ${plural(items.length, "pair", "pairs")}`, "data-pairs": items.length,
        });
        bar.style.height = Math.max(1, items.length * step) + "px";
        chart.append(bar);
        continue;
      }
      items.forEach((item, level) => {
        const key = String(item.seed);
        chart.append(put(`dot ${directionOf(item)}${key === pair ? " chosen" : ""}`, item.delta, AXIS + 3 + level * step,
          { title: key + " · " + signed(item.delta, exact(item.delta)), ...(choose ? { onclick: () => choose(key) } : {}) }));
      });
    }
    if (interval) {
      const reachMark = put("interval", interval.lower, AXIS - 13);
      reachMark.style.width = at(interval.upper) - at(interval.lower) + "%";
      chart.append(reachMark, put("mean", c.mean_delta, AXIS - 13));
    }
    const text = shown ? shown.write : scoreText([low, high]);
    const label = value => put("tick" + (at(value) < 12 ? " first" : at(value) > 88 ? " last" : ""), value, 0, {},
      value === 0 ? "0" : signed(value, text(value)));
    chart.append(label(0));
    if (at(0) > 24) chart.append(label(low));
    if (at(0) < 76) chart.append(label(high));
    return chart;
  }

  const observation = (value, score) => !value ? "Missing" : value.status === "ok" ? score(value.score) : value.status;

  // One seed for every world is said once, above the table, and leaves its room to the scores.
  function rowNames(rows) {
    const seeds = new Set(rows.map(item => item.baseline?.seed ?? item.candidate?.seed ?? null));
    const worlds = new Set(rows.map(item => item.world));
    const one = seeds.size === 1 && !seeds.has(null) && !worlds.has(undefined) && worlds.size === rows.length;
    return one ? { heading: "World", seed: [...seeds][0], name: item => item.world }
      : { heading: rows[0].world ? "World · Seed" : "Seed", seed: null, name: item => String(item.seed) };
  }

  function rowsTable(h, rows, all, pair, choose) {
    const score = scoreText(all.flatMap(item => [item.baseline?.score, item.candidate?.score, item.delta]));
    const { heading, name } = rowNames(all);
    const cell = item => {
      const key = String(item.seed);
      if (!choose) return name(item);
      return h("button", { type: "button", class: "quiet row-name" + (key === pair ? " selected" : ""), title: key,
        "aria-pressed": String(key === pair), onclick: () => choose(key === pair ? null : key) }, name(item));
    };
    return h("div", { class: "score-table whole kept" }, h("table", {
      onkeydown: event => {
        const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
        const names = [...event.currentTarget.querySelectorAll(".row-name")], index = names.indexOf(event.target);
        if (!step || index < 0) return;
        event.preventDefault(); names[Math.max(0, Math.min(names.length - 1, index + step))].focus();
      } },
      h("thead", {}, h("tr", {}, ...[heading, "Baseline", "Candidate", "Δ"].map(label => h("th", { scope: "col" }, label)))),
      h("tbody", {}, ...rows.map(item => h("tr", {}, h("td", {}, cell(item)), h("td", {}, observation(item.baseline, score)),
        h("td", {}, observation(item.candidate, score)), h("td", {}, finite(item.delta) ? signed(item.delta, score(item.delta)) : "—"))))));
  }

  // `reading` keeps what the reader chose: which rows, all of them or the first few.
  // `path` is the file the rows were read from. `verdict` stands beside the number.
  function view(c, ui, { reading = {}, pair = null, onPair = null, path = null, verdict = null } = {}) {
    const { h, row, status, detail, button } = ui;
    const shown = estimate(c), interval = intervalOf(c);
    const paired = c.comparison_status === "paired", rows = lossesFirst(c.rows || []);
    const body = h("div", { class: "stack" });
    const counts = Object.entries(DIRECTIONS).map(([key, direction]) => [key, direction, rows.filter(direction.test).length])
      .filter(([key, , count]) => count || key !== "missing");
    const choose = onPair ? key => { pair = key; onPair(key); draw(); } : null;
    const seed = rows.length ? rowNames(rows).seed : null;
    function draw() {
      const kind = rows.some(DIRECTIONS[reading.kind]?.test || (() => true)) ? reading.kind ?? null : null;
      const matching = kind ? rows.filter(DIRECTIONS[kind].test) : rows;
      const large = matching.length > SMALL_TABLE;
      const last = Math.max(0, Math.ceil(matching.length / PAGE_ROWS) - 1);
      const page = Math.max(0, Math.min(reading.page || 0, last));
      const first = page * PAGE_ROWS;
      const visible = large ? matching.slice(first, first + PAGE_ROWS)
        : reading.all ? matching : matching.slice(0, FIRST_ROWS);
      const change = step => { reading.page = page + step; draw(); };
      const pages = large ? row(
        status(`${first + 1}–${first + visible.length} of ${matching.length}`),
        page > 0 ? button("Previous rows", () => change(-1), "quiet") : null,
        page < last ? button("Next rows", () => change(1), "quiet") : null,
      ) : null;
      const chosen = rows.find(item => String(item.seed) === pair);
      const tab = (key, label, tone) => h("button", { type: "button", class: "quiet " + tone + (key === kind ? " selected" : ""),
        "aria-pressed": String(key === kind), onclick: () => { reading.kind = key; reading.page = 0; draw(); } }, label);
      body.replaceChildren(...[
        pairedChart(h, c, shown, pair, choose),
        h("div", { class: "row tabs", role: "group", "aria-label": "Rows" }, tab(null, "All " + rows.length, ""),
          ...counts.map(([key, direction, count]) => count ? tab(key, said(key, count), direction.tone) : status(said(key, count)))),
        pages, rowsTable(h, visible, rows, pair, choose),
        !large && matching.length > FIRST_ROWS ? button(reading.all ? "First " + FIRST_ROWS : "All " + matching.length + " rows",
          () => { reading.all = !reading.all; draw(); }, "quiet") : null,
        chosen ? h("div", { class: "stack" }, row(h("strong", {}, String(chosen.seed)),
          status("Δ " + (finite(chosen.delta) ? signed(chosen.delta, exact(chosen.delta)) : "Missing")),
          path ? button(path + (chosen.line ? " · L" + chosen.line : ""),
            () => ui.show("source", { path, ...(chosen.line ? { line: chosen.line } : {}) }), "quiet") : null),
          onPair && path ? globalThis.NotebookQuestions?.answer(ui, path, c.source_digest, pair) : null,
          detail("Trial and evaluator receipts", chosen)) : null,
      ].filter(Boolean));
    }
    if (rows.length) draw();
    const rounded = c.directions?.rounded ? rows.filter(item => item.delta !== item.raw_delta) : [];
    return h("div", { class: "stack answer" },
      paired && shown ? null : row(paired ? null : status(sentence(c.comparison_status), "warn"), shown ? null : verdict),
      shown ? headline(h, c, verdict) : null,
      status([shown && (interval?.reported || interval?.computed) ? `${interval.name} ${shown.write(interval.lower)} to ${shown.write(interval.upper)}` :
        paired && c.standard_error === 0 ? NO_SPREAD : null,
        (c.complete_pairs === c.denominator ? "" : (c.complete_pairs || 0) + " of ") + plural(c.denominator, "pair", "pairs"),
        c.slice ? sentence(c.slice) : null].filter(Boolean).join(" · ")),
      rows.length ? body : status(c.notice || "No individual rows retained", "warn"),
      h("details", {}, h("summary", {}, "Details"), h("div", { class: "stack" },
        NotebookParts.facts(h, [["Mean paired change", exact(c.mean_delta)], ["Standard error", exact(c.standard_error)],
          ["Evaluation", c.slice || "Unmatched"], ...(seed ? [["Seed", seed]] : []), ["Elapsed", elapsedText(c.elapsed_seconds)], ["Cost", costText(c.cost)],
          ...(c.reported_development_score == null ? [] : [["Development score", exact(c.reported_development_score)]])]),
        ...NotebookParts.recordParts(h, button, { "Paired t interval": c.paired_interval, "Reported interval": c.reported_ci, "Reported held-out aggregate": c.reported_held_out,
          "Score precision": rounded.length ? rounded.map(item => (
            { world: item.world, raw_difference: item.raw_delta, within_one_float_step: true })) : null,
          Provenance: {
          objective: c.objective, baseline: c.baseline_policy_revision,
          receipts: c.source_digests, run_id: c.run_id, trial_id: c.trial_id, policy: c.policy_revision,
          evaluator: c.evaluator_revision, protocol: c.protocol, budget: c.budget, source_digest: c.source_digest,
          } }))));
  }

  // A saved trial uses the same quote as a comparison of runs. Its numbers always describe all pairs.
  function line(c, pair, includeRows = false) {
    const clean = text => String(text ?? "").replace(/[\r\n\u2028\u2029]+/g, " ").replaceAll(" · ", " / ");
    const number = value => finite(value) ? String(Number(value.toPrecision(7))) : "—";
    const paired = c.comparison_status === "paired" && c.complete_pairs === c.denominator && finite(c.mean_delta);
    const interval = paired ? intervalOf(c) : null;
    const band = interval?.computed || interval?.reported
      ? (interval.computed ? "95% interval" : interval.name) + " " + number(interval.lower) + " to " + number(interval.upper) : null;
    const selected = pair == null ? null : c.rows?.find(item => String(item.seed) === String(pair));
    const rows = selected ? [selected] : includeRows ? c.rows || [] : [];
    const scope = selected ? String(pair).replace(/[\r\n\u2028\u2029]+/g, " ") + " selected." :
      rows.length + " of " + (c.selected_rows ?? rows.length) + ((c.selected_rows ?? rows.length) < c.denominator ? " selected." : ".");
    const describe = item => "  * " + (selected ? "" : clean(item.seed ?? item.world) + " ")
      + "baseline=" + clean(observation(item.baseline, number)) + " candidate=" + clean(observation(item.candidate, number))
      + (paired && finite(item.delta) ? " Δ=" + number(item.delta) : "");
    const count = (paired ? "" : (c.complete_pairs || 0) + " of ") + plural(c.denominator, "pair", "pairs");
    const { losses, ties, gains } = c.directions || {};
    const counts = paired && [losses, ties, gains].every(n => Number.isSafeInteger(n) && n >= 0)
      && losses + ties + gains === c.denominator
      ? "Pairs: " + [plural(losses, "loss", "losses"), plural(ties, "tie", "ties"), plural(gains, "gain", "gains")].join(" · ")
      : null;
    const mean = paired ? "mean Δ " + signed(c.mean_delta, number(c.mean_delta))
      + (finite(c.standard_error) && c.standard_error > 0 ? " ± " + number(c.standard_error) + " SE" : "") : "not comparable";
    return [
      ["Saved trial", clean(c.run_id), clean(c.trial_id), clean(c.source_digest)].filter(Boolean).join(" · "),
      ["Result candidate", mean, band, interval?.computed ? "paired t" : interval?.reported ? "reported" : null,
        paired && !interval && c.standard_error === 0 ? NO_SPREAD : null,
        count, clean(c.objective), clean(c.slice), paired ? null : sentence(clean(c.comparison_status)), clean(c.notice)]
        .filter(Boolean).join(" · "),
      ["Baseline " + clean(c.baseline_policy_revision || "not named"), "candidate " + clean(c.policy_revision),
        clean(c.protocol), clean(c.evaluator_revision)].join(" · "),
      counts,
      rows.length ? "Full comparison statistics above. Rows shown: " + scope : null,
      ...rows.map(describe),
    ].filter(Boolean).join("\n");
  }

  return { estimate, headline, intervalOf, line, lossesFirst, NO_SPREAD, pairedChart, said, view };
})();
if (typeof globalThis !== "undefined") globalThis.NotebookExperimentAnswer = NotebookExperimentAnswer;
