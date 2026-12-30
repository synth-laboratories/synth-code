// Every action a page keeps closed, by name, so the palette reaches it. `reveal` opens a part of the
// page and `press` presses the page's own button; neither is a second way to do the work.
const NotebookActions = (() => {
  "use strict";
  const list = (panel, page, entries) => entries.map(([title, patch]) => ({ title, page, panel, patch }));
  const all = [
    ...list("authors", "Notebook", [["Show authors", {}]]),
    ...list("experiment", "Experiment", [
      ["Record decision", { reveal: "decision" }], ["Pinned figures and files", { reveal: "pinned" }],
      ["Run Python cell", { reveal: "cell" }], ["Open run", { reveal: "runs" }],
      ["Compare runs", { reveal: "compare" }], ["Show cell graph", { reveal: "graph" }],
      ["Import or export Jupyter", { reveal: "jupyter" }], ["Edit comparison source", { press: "Edit source" }],
      ["Question from plot", { reveal: "question" }], ["Static figure", { reveal: "figure" }]]),
    ...list("evidence", "Evidence", [
      ["Pin claim", { reveal: "pin" }], ["Verify package", { reveal: "verify" }],
      ["Record evidence review", { reveal: "review" }]]),
    ...list("widgets", "Agent tools", [
      ["Tool script", { reveal: "script" }], ["Tool rows", { reveal: "preview" }],
      ["Tool versions", { reveal: "versions" }]]),
    ...list("views", "Views", [["New view", { viewID: null, creating: true }]]),
    ...list("inbox", "Needs you", [["New named thread", { reveal: "thread" }]]),
    ...list("plan", "Plan", [["Workflow DAG", { reveal: "workflow" }]]),
    ...list("access", "Agent access", [["This Mac Store", { reveal: "local_store" }], ["Providers & keys", { reveal: "providers" }]]),
    ...list("ask", "Ask", [
      ["New thread", { press: "＋" }], ["Quote in message", { press: "Quote" }],
      ["Recent turns in message", { press: "Recent turns" }], ["Context of message", { press: "Context" }],
      ["Queue message", { press: "Queue" }], ["Fork conversation", { press: "Fork" }],
      ["Thread plan", { press: "Plan" }]]),
    ...list("theory", "Proof", [
      ["Check", { press: "Check" }], ["Chautauqua Lite", { reveal: "chautauqua" }],
      ["Dependencies", { reveal: "dependencies" }], ["Check history", { reveal: "history" }],
      ["Assumptions", { reveal: "assumptions" }], ["Obligations", { reveal: "obligations" }],
      ["Linked declarations", { reveal: "linked" }], ["Correspondence review", { reveal: "correspondence" }],
      ["Staleness preview", { reveal: "staleness" }], ["Check time limit", { reveal: "options" }]]),
    ...list("paper", "Paper", [
      ["Build", { press: "Build" }], ["Find in manuscript", { press: "Find in manuscript" }],
      ["Trace evidence", { press: "Trace evidence" }], ["Show in PDF", { press: "Show in PDF" }],
      ["Equations", { press: "Equations" }], ["Insert evidence", { reveal: "insert" }],
      ["Cite reference", { reveal: "citations" }], ["Evidence cited in paper", { reveal: "cited" }],
      ["Paper references", { reveal: "references" }], ["Build settings", { reveal: "build" }],
      ["Claim trail", { reveal: "trail" }], ["Manuscript from findings", { reveal: "findings" }]]),
  ];
  // Pages that the row of tabs leaves out. The palette lists them before a word is typed.
  const places = [["Views", "views", {}], ["Agent tools", "widgets", { toolID: null }], ["Version history", "history", {}]]
    .map(([title, panel, patch]) => ({ title, page: "Research", panel, patch }));
  // A panel name opens its contents. In particular, typing Proof or Evidence
  // must not select the first operation (Check or Pin claim) on that panel.
  const panels = [
    ["Evidence", "evidence"], ["Proof", "theory"], ["Experiment", "experiment"],
    ["Graph", "graph"], ["Plan and changes", "plan"], ["Outline", "outline"], ["Paper", "paper"],
    ["Visuals · Views", "views"], ["Blocks · Outline", "outline"],
    ["Trials · Compare runs", "experiment", { reveal: "compare" }],
  ].map(([title, panel, patch = {}]) => ({ title, page: "Research", panel, patch }));
  const findPlaces = text => {
    const query = text.trim().toLowerCase();
    const results = places.filter(item => item.title.toLowerCase().includes(query));
    if (query.length >= 3) results.push(...panels.filter(item => item.title.toLowerCase().startsWith(query)));
    return results;
  };
  // An action matches on its own words or on its page's name.
  const find = text => {
    const needle = text.trim().toLowerCase();
    return needle.length < 2 ? [] : all.filter(item => (item.page + " " + item.title).toLowerCase().includes(needle));
  };
  return { all, places, find, findPlaces };
})();
if (typeof globalThis !== "undefined") globalThis.NotebookActions = NotebookActions;
