const NotebookExperimentOutputs = (() => {
  "use strict";

  const IMAGE_TYPES = { png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg" };
  const TEXT_TYPES = new Set(["csv", "tsv", "txt", "json", "md", "log", "tex"]);
  const TEXT_CHARACTERS = 20000;
  // Mirrors KEPT_METHOD_PREFIX in notebook_experiment_outputs.py.
  const KEPT_METHOD_PREFIX = "reviewed cell output ";
  const REFUSALS = {
    symlink: "Link", hard_link: "Hard link", not_regular: "Not a file",
    unreadable: "Unreadable", unsafe_name: "Unsafe name", too_deep: "Too deep",
  };

  const GAIN_ACTION_LABEL = "Accept gain";
  const KEEP_WITH_QUESTION_LABEL = "Keep with question";
  const DECISION_LABELS = Object.freeze({
    inconclusive: "Inconclusive",
    keep: GAIN_ACTION_LABEL,
    reject: "Reject",
  });
  const decisionLabel = verdict => DECISION_LABELS[verdict] || String(verdict || "");

  const suffix = name => name.split(".").pop().toLowerCase();
  const isKept = pin => pin.method.startsWith(KEPT_METHOD_PREFIX);
  const clearReview = state => { delete state.keepReview; };

  function formatBytes(bytes) {
    if (bytes < 1024) return bytes + " B";
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KB";
    return (bytes / (1024 * 1024)).toFixed(1) + " MB";
  }

  const NOT_RECORDED = "Not recorded";
  const amount = value => new Intl.NumberFormat(undefined, { maximumSignificantDigits: 6 }).format(value);
  // Three digits of a time are known at best; from 100 s on, whole seconds.
  const elapsedText = seconds => seconds == null ? NOT_RECORDED : new Intl.NumberFormat(undefined,
    seconds < 100 ? { maximumSignificantDigits: 3 } : { maximumFractionDigits: 0 }).format(seconds) + " s";

  // Text for scores shown in one column: the same decimals for all, four digits in the largest,
  // a true minus, and a value too small for that written out instead of shown as zero. What is left
  // of a subtraction of equal scores (below one part in 10^12 of the largest) is zero.
  function scoreText(values) {
    const known = values.filter(value => Number.isFinite(value) && value !== 0);
    const largest = Math.max(0, ...known.map(Math.abs));
    const places = !known.length || known.every(Number.isInteger) ? 0
      : Math.max(0, Math.min(6, 3 - Math.floor(Math.log10(largest))));
    return value => {
      if (!Number.isFinite(value)) return "—";
      if (Math.abs(value) < largest * 1e-12) return (0).toFixed(places);
      const text = value.toFixed(places);
      return (value !== 0 && Number(text) === 0 ? amount(value) : text).replace("-", "−");
    };
  }

  function costText(cost) {
    if (cost == null || cost.micros === null) return NOT_RECORDED;
    if (!Number.isFinite(cost.micros) || !/^[A-Z]{3}$/.test(cost.currency)) return JSON.stringify(cost);
    return new Intl.NumberFormat(undefined, { style: "currency", currency: cost.currency, maximumFractionDigits: 6 })
      .format(cost.micros / 1e6);
  }

  function seedText(seed) {
    if (seed.state === "not_declared") return "Seed not declared";
    return Object.entries(seed.values).map(([key, value]) =>
      (key === "seed" ? "Seed" : key) + " " + (Array.isArray(value) ? value.join(", ") : value)).join(" · ").slice(0, 120);
  }

  // Codes from FailureCode in notebook_cell_failure.py.
  const FAILURES = {
    missing_package: failure => "Package missing · " + failure.package,
    stopped_while_importing: failure => "Stopped while importing" + (failure.package ? " " + failure.package : " packages"),
  };

  const STATES = { in_doubt: "Completion unconfirmed", succeeded: "Finished", failed: "Failed", timed_out: "Timed out", cancelled: "Cancelled", running: "Running" };

  const stateText = report => STATES[report.status] || report.status.replaceAll("_", " ");

  function renderRun(report, { h, row, status, detail }) {
    const failure = report.failure ? FAILURES[report.failure.code](report.failure) : null;
    return h("div", { class: "stack" },
      row(status(stateText(report), report.status === "succeeded" ? "" : report.status === "failed" ? "bad" : "warn"),
        failure ? status(failure, "bad") : null,
        report.status === "timed_out" ? status(report.request.timeout_seconds + " s limit") : null,
        report.stale ? status("Inputs changed", "warn")
          : report.project_changed ? status("Earlier notebook · same inputs") : null,
        environmentStatus(report.request.environment, status), status(seedText(report.seed)),
        status("Time · " + elapsedText(report.elapsed_seconds))),
      report.diagnostics ? h("p", {}, report.diagnostics) : null,
      report.stdout ? h("details", {},
        h("summary", {}, report.failure?.code === "missing_package" ? "Output and traceback" : "Output"),
        h("pre", { class: "code" }, report.stdout)) : null,
      detail("Details", { Run: report.action_id, "Reviewed revision": report.reviewed_digest,
        "Run request": report.request, "Output SHA-256": report.output_digest }));
  }

  const PREPARATION = { not_prepared: "Environment not prepared", packages_changed: "Packages changed since preparation" };

  function reviewStatus(review, { row, status, button, show }) {
    const unprepared = PREPARATION[review.preparation];
    return row(status(review.request.timeout_seconds + " s limit"),
      environmentStatus(review.request.environment, status),
      unprepared ? status(unprepared, "warn") : null,
      unprepared ? button("Cell Python", () => show("tools"), "quiet") : null);
  }

  function environmentStatus(environment, status) {
    const version = "Python " + environment.python.split(" ")[0];
    return status(environment.digest ? version + " · Project packages" : version);
  }

  function shownFile(shown, h) {
    const type = IMAGE_TYPES[suffix(shown.name)];
    if (type) {
      const image = h("img", { class: "grow", "aria-label": shown.name, src: "data:" + type + ";base64," + shown.data });
      image.alt = shown.name; image.style.maxWidth = "100%"; image.style.height = "auto";
      return image;
    }
    const bytes = Uint8Array.from(atob(shown.data), letter => letter.charCodeAt(0));
    const text = new TextDecoder("utf-8").decode(bytes);
    return h("div", { class: "stack" },
      h("pre", { class: "code" }, text.slice(0, TEXT_CHARACTERS)),
      text.length > TEXT_CHARACTERS ? h("span", { class: "status warn" }, "First 20,000 characters") : null);
  }

  function keepForm(ui, report, file, { blockField, selectedBlock }) {
    const { state, call, h, row, button, field, input, status, detail, refresh, changed } = ui;
    const keep = state.keep, review = state.keepReview;
    const edit = key => value => { keep[key] = value; clearReview(state); };
    const params = () => ({
      action_id: report.action_id, output_name: file.name, block_id: selectedBlock(),
      project_path: keep.path, caption: keep.caption, author: state.author || "",
    });
    return h("div", { class: "stack" }, blockField(),
      field("File name", input(keep.path, "", edit("path"))),
      field("Caption", input(keep.caption, "", edit("caption"), true)),
      NotebookParts.author(ui, () => clearReview(state)),
      row(button("Review file", async () => {
          state.keepReview = await call("experiment/output_preview", params()); await refresh();
        }), button("Discard", () => { delete state.keep; clearReview(state); return refresh(); }, "quiet"),
        review ? status("Review ready", "good") : null),
      review ? h("div", { class: "stack" }, detail("File, run and environment", review.keep),
        review.copied ? null : status("Digest only", "warn"),
        button(review.copied ? "Approve and pin file" : "Approve and keep file", async () => {
          if (state.keepReview !== review) throw Error("File review changed");
          state.keptFile = await call("experiment/output_pin", { ...params(), approval_digest: review.approval_digest });
          delete state.keep; clearReview(state); await changed();
        }, "primary")) : null);
  }

  function renderOutputs(ui, report, claim) {
    const { state, call, h, row, card, button, status, detail, refresh } = ui;
    if (!report.output_files.length && !report.refused_outputs.length) return null;
    const mine = item => item && item.action_id === report.action_id;
    return card("Output files",
      report.output_files.map(file => h("div", { class: "stack" },
        row(h("span", { class: "mono" }, file.name), status(formatBytes(file.size)),
          IMAGE_TYPES[suffix(file.name)] || TEXT_TYPES.has(suffix(file.name)) ? button("Show", async () => {
            const shown = await call("experiment/output_read", { action_id: report.action_id, output_name: file.name });
            state.shownOutput = { action_id: report.action_id, ...shown }; await refresh();
          }, "quiet") : null,
          globalThis.NotebookQuestions?.keep(ui, () => ({
            kind: "output", action_id: report.action_id, output_name: file.name, sha256: file.sha256,
          })),
          button(ui.keepWithQuestion ? KEEP_WITH_QUESTION_LABEL : "Keep", () => {
            if (ui.keepWithQuestion) return ui.keepWithQuestion(report, file);
            state.keep = { action_id: report.action_id, name: file.name, path: file.name.split("/").pop(), caption: "" };
            clearReview(state); delete state.keptFile; return refresh();
          }, "quiet"),
          ui.acceptGain ? button(GAIN_ACTION_LABEL, () => ui.acceptGain(report, file), "quiet") : null),
        mine(state.shownOutput) && state.shownOutput.name === file.name ? shownFile(state.shownOutput, h) : null,
        mine(state.keep) && state.keep.name === file.name ? keepForm(ui, report, file, claim) : null)),
      report.refused_outputs.map(item => row(h("span", { class: "mono" }, item.name),
        status("Not kept · " + REFUSALS[item.reason], "warn"))),
      report.output_files.length ? detail("SHA-256", Object.fromEntries(report.output_files.map(file => [file.name, file.sha256]))) : null,
      state.keptFile ? row(state.keptFile.evidence.status === "current"
        ? status("File pinned", "good") : status("File kept · " + state.keptFile.evidence.status, "warn"), h("span", { class: "mono" }, state.keptFile.project_path)) : null);
  }

  return {
    DECISION_LABELS, GAIN_ACTION_LABEL, KEEP_WITH_QUESTION_LABEL,
    costText, decisionLabel, elapsedText, environmentStatus, isKept, renderOutputs, renderRun, reviewStatus, scoreText, stateText,
  };
})();
if (typeof globalThis !== "undefined") globalThis.NotebookExperimentOutputs = NotebookExperimentOutputs;
