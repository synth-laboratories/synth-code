"use strict";

const el = (tag, text) => {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  return element;
};
const view = document.querySelector("#view");
const error = document.querySelector("#error");
const tabs = document.querySelector("#tabs");
let state;
let active = location.hash === "#proof" ? "proof" : "research";
let openedLesson = null;

const checkNames = {
  statement: "Statement review", compile: "Compilation", replay: "Approved-target replay",
  economic: "Economic model audit", mathematical: "Mathematical audit",
  didactic: "Didactic review", publication: "Human publication approval",
};
const phases = ["Setting", "Problem description", "Cruxes", "Solution sketch", "Solution details"];
const colors = ["#126653", "#a94c2c", "#58519b", "#845e19"];
const isRecall = new Set(["teach-back answer", "teach-back grading", "counterfactual answer", "counterfactual grading"]);
const decimal = (fraction) => {
  const fields = fraction.split("/").map(Number);
  return fields.length === 1 ? fields[0] : fields[0] / fields[1];
};

async function request(path, body) {
  const response = await fetch(path, body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error);
  return data;
}

function report(cause) {
  error.hidden = false;
  error.textContent = cause.message;
}

async function reload() {
  state = await request("state");
  render();
}

function rows(entries) {
  const list = el("dl");
  for (const [name, value] of entries) list.append(el("dt", name), el("dd", value));
  return list;
}

function details(title, content) {
  const panel = el("details");
  panel.append(el("summary", title), content);
  return panel;
}

// Treat all source text as data, including inline HTML.
function typeset(parent, source) {
  const pattern = /\\\[([\s\S]*?)\\\]|\\\(([\s\S]*?)\\\)|\$\$([\s\S]*?)\$\$|(?<!\\)\$(?!\s)([^\n$]+?)(?<!\s)\$|`([^`\n]+)`|\*\*([^*]+)\*\*/g;
  let offset = 0;
  for (const match of source.matchAll(pattern)) {
    parent.append(source.slice(offset, match.index));
    if (match[5]) {
      parent.append(el("code", match[5]));
    } else if (match[6]) {
      const emphasis = el("strong");
      typeset(emphasis, match[6]);
      parent.append(emphasis);
    } else {
      const displayMode = match[1] !== undefined || match[3] !== undefined;
      const formula = el("span");
      formula.className = displayMode ? "equation" : "inline-math";
      const term = match[1] ?? match[2] ?? match[3] ?? match[4];
      if (term.length > 4096) {
        formula.textContent = match[0];
      } else {
        try {
          window.katex.render(term, formula, {
            output: "mathml", displayMode, throwOnError: true, trust: false, maxExpand: 200, maxSize: 12,
          });
        } catch (error) {
          if (!(error instanceof window.katex.ParseError)) throw error;
          formula.append(el("code", match[0]));
        }
      }
      parent.append(formula);
    }
    offset = match.index + match[0].length;
  }
  parent.append(source.slice(offset));
}

function paperTable(lines) {
  const cells = line => line.trim().slice(1, -1).split("|").map(value => value.trim());
  const aligns = cells(lines[1]);
  const wrap = el("div");
  wrap.className = "scroll";
  const table = el("table");
  const header = el("thead");
  const body = el("tbody");
  for (const [i, line] of lines.entries()) {
    if (i === 1) continue;
    const row = el("tr");
    for (const [j, value] of cells(line).entries()) {
      const cell = el(i ? "td" : "th");
      if (aligns[j]?.endsWith(":")) cell.className = "numeric";
      typeset(cell, value);
      row.append(cell);
    }
    (i ? body : header).append(row);
  }
  table.append(header, body);
  wrap.append(table);
  return wrap;
}

function mathText(text) {
  const block = el("div");
  block.className = "prose";
  for (const part of text.trim().split(/\r?\n\s*\n/)) {
    const lines = part.split(/\r?\n/);
    const heading = /^(#{1,6})\s+(.+)/.exec(lines[0]);
    if (heading) {
      const title = el(heading[1].length === 1 ? "h2" : "h3");
      typeset(title, heading[2]);
      block.append(title);
      lines.shift();
    }
    if (!lines.length) continue;
    if (lines.length >= 2 && /^\s*\|[\s:|-]+\|\s*$/.test(lines[1]) &&
        lines.every(line => /^\s*\|.*\|\s*$/.test(line))) {
      block.append(paperTable(lines));
    } else if (lines.every(line => /^[-*] +/.test(line))) {
      const list = el("ul");
      for (const line of lines) {
        const item = el("li");
        typeset(item, line.slice(2));
        list.append(item);
      }
      block.append(list);
    } else {
      const line = el("p");
      typeset(line, lines.join("\n"));
      block.append(line);
    }
  }
  return block;
}

function spread(kind) {
  const columns = el("div");
  columns.className = "spread " + kind;
  const article = el("article");
  const side = el("aside");
  article.className = "reading";
  columns.append(article, side);
  view.append(columns);
  return [article, side];
}

function outline(side, paper) {
  const sections = paper.querySelectorAll("h3");
  if (sections.length < 2) return;
  const title = el("h2", "In this note");
  title.className = "outline-label";
  const contents = el("ol");
  contents.className = "contents";
  for (const section of sections) {
    const item = el("li");
    const button = el("button", section.textContent);
    button.onclick = () => {
      section.tabIndex = -1;
      section.focus({preventScroll: true});
      section.scrollIntoView({block: "start"});
    };
    item.append(button);
    contents.append(item);
  }
  side.append(title, contents);
}

function external(href, title) {
  const link = el("a", title);
  link.href = href;
  link.rel = "noreferrer";
  return link;
}

function research() {
  const [paper, side] = spread("research");
  const {explanation, argument, source} = state.artifacts;
  if (state.checkpoint) {
    paper.append(el("h2", "Latest checkpoint"), mathText(state.checkpoint.note));
  }
  if (explanation) {
    const body = mathText(explanation);
    if (body.firstChild?.tagName === "H2" && body.firstChild.textContent === state.question) {
      body.firstChild.remove();
    }
    paper.append(body);
  }
  if (source) paper.append(details("Source and question", mathText(source)));
  if (argument) paper.append(details("Surviving argument", mathText(argument)));
  if (!paper.childElementCount) {
    paper.append(el("h2", "Research"), el("p", "No checkpoint yet"));
  }
  outline(side, paper);
  side.append(el("h2", "Project"), rows([
    ["Workspace", state.project.project], ["Research verdict", state.project.research],
    ["Revision", state.project.revision],
  ]));
}

function chart(canvas, series, start, end, clock, label, zoom) {
  const width = Math.max(245, canvas.clientWidth);
  const height = 196;
  canvas.width = width * 2;
  canvas.height = height * 2;
  const ctx = canvas.getContext("2d");
  ctx.scale(2, 2);
  const x = t => 47 + (t - start) * (width - 70) / (end - start);
  const floor = zoom ? Math.min(...series.map(s => lineValue(s.points, start))) : 0;
  const top = Math.max(floor + 1e-8, ...series.flatMap(s => s.points.map(p => p[1])));
  const y = m => 159 - 115 * (m - floor) / (top - floor);
  ctx.fillStyle = "#213f39";
  ctx.font = "600 13px system-ui";
  ctx.fillText(label, 3, 17);
  ctx.font = "11px system-ui";
  const ticks = width < 360 ? 2 : 4;
  for (let i = 0; i <= ticks; i++) {
    const t = start + (end - start) * i / ticks;
    const mass = floor + (top - floor) * i / ticks;
    ctx.fillStyle = "#62746f";
    ctx.textAlign = "right";
    ctx.fillText(String(+mass.toFixed(3)), 41, y(mass) + 4);
    ctx.textAlign = "center";
    ctx.fillText(String(+t.toFixed(3)), x(t), 179);
    ctx.fillStyle = "#e0e9e6";
    ctx.fillRect(47, y(mass), width - 70, 1);
  }
  ctx.save();
  ctx.beginPath();
  ctx.rect(44, 32, width - 60, 133);
  ctx.clip();
  for (const [i, item] of series.entries()) {
    ctx.beginPath();
    ctx.strokeStyle = colors[i];
    ctx.lineWidth = 2.5;
    ctx.setLineDash(i % 2 ? [6, 4] : []);
    ctx.moveTo(x(start), y(lineValue(item.points, start)));
    for (const [t,m] of item.points) if (t > start && t <= end) ctx.lineTo(x(t), y(m));
    ctx.lineTo(x(end), y(lineValue(item.points, end)));
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.beginPath();
    ctx.fillStyle = colors[i];
    ctx.arc(x(clock), y(lineValue(item.points, clock)), 4, 0, 2*Math.PI);
    ctx.fill();
  }
  ctx.restore();
  if (clock >= start && clock <= end) {
    ctx.fillStyle = "#344f49";
    ctx.fillRect(x(clock), 31, 1, 130);
  }
}

function svg(parent, tag, attrs, text) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k,v] of Object.entries(attrs)) node.setAttribute(k, v);
  if (text !== undefined) node.textContent = text;
  parent.append(node);
  return node;
}

function network(data, select) {
  const host = el("div");
  host.className = "network";
  const width = Math.max(660, data.nodes.length * 110);
  const scene = svg(host, "svg", {viewBox: `0 0 ${width} 240`, "aria-label": "Queue network"});
  const x = id => 43 + (width - 86) * data.nodes.indexOf(id) / (data.nodes.length - 1);
  const marker = svg(svg(scene,"defs",{}),"marker",{id:"tip",viewBox:"0 0 10 10",refX:9,refY:5,
    markerWidth:5,markerHeight:5,orient:"auto"});
  svg(marker,"path",{d:"M0 0 L10 5 L0 10 Z",fill:"#66817b"});
  const links=svg(scene,"g",{class:"links"});
  const groups = data.edges.map((e,i) => {
    const a=x(e.tail), b=x(e.head), sign=Math.sign(b-a);
    const adjacent = Math.abs(data.nodes.indexOf(e.tail)-data.nodes.indexOf(e.head)) === 1;
    const siblings = data.edges.slice(0,i).filter(p=>p.tail===e.tail && p.head===e.head).length;
    const bend = adjacent ? (siblings ? 88 : 0) : (data.nodes.indexOf(e.tail)%2 ? 170 : -170);
    const mid=(a+b)/2;
    const end = Math.atan2(-bend,(b-a)/2);
    const path = `M${a+19*sign} 120 Q${mid} ${120+bend} ${b-22*Math.cos(end)} ${120-22*Math.sin(end)}`;
    const group = svg(scene,"g",{tabindex:0,role:"button","aria-label":`Edge ${e.id} from ${e.tail} to ${e.head}`});
    const hit=svg(links,"path",{d:path,class:"hit"});
    hit.onclick=()=>select(i);
    const arc=svg(links,"path",{d:path,class:"arc","marker-end":"url(#tip)"});
    const y=120+bend/2;
    svg(group,"rect",{x:mid-22,y:y-14,width:44,height:28,rx:8});
    svg(group,"text",{x:mid,y:y+4},e.id);
    const bars=data.cases.map((c,j)=>svg(group,"rect",{x:mid-19,y:y+16+j*4,height:3,width:0,fill:colors[j],class:"load"}));
    group.onclick=()=>select(i);
    group.onkeydown=event=>{
      if (event.key==="Enter" || event.key===" ") {event.preventDefault(); select(i);}
    };
    return {group,bars,arc};
  });
  for (const id of data.nodes) {
    svg(scene,"circle",{cx:x(id),cy:120,r:18,class:id===data.source||id===data.sink?"terminal":"junction"});
    svg(scene,"text",{x:x(id),y:125,class:"node"},id);
  }
  return {host,groups};
}

let cursorTimer, pendingCursor, publishing = false;
async function publishCursor() {
  if (publishing || !pendingCursor) return;
  publishing = true;
  const payload = pendingCursor;
  pendingCursor = null;
  try { await request("cursor", payload); } catch (cause) { report(cause); }
  finally { publishing = false; if (pendingCursor) publishCursor(); }
}

function lineValue(points, clock) {
  for (let i = 1; i < points.length; i++) {
    const [right, last] = points[i];
    const [left, first] = points[i - 1];
    if (clock <= right) return first + (last - first) * (clock - left) / (right - left);
  }
  return points.at(-1)[1];
}

function witnessView(witness) {
  const { data, queues, arrivals } = witness;
  const figure = el("figure");
  figure.className = "witness";
  const title = el("div");
  title.className = "witness-title";
  title.append(el("h2", "Exact queue witness"), el("span", `Mass ${data.mass} · ${data.edges.length} edges`));
  const cards = el("div");
  cards.className = "rates";
  const finishes = data.cases.map(item => decimal(item.completion));
  data.cases.forEach((item,i) => {
    const card = el("button");
    card.className = "rate c"+i;
    card.append(el("span", `Rate ${item.rate} · finish`), el("strong", String(finishes[i])));
    card.onclick=()=>jump(finishes[i]);
    cards.append(card);
  });
  if (finishes.length===2) {
    const delta=el("div");
    delta.className="rate delta";
    const diff=finishes[1]-finishes[0];
    delta.append(el("span","Finish difference"),el("strong",(diff>0?"+":"")+Number(diff.toPrecision(9))));
    cards.append(delta);
  }
  figure.append(title,cards);
  const controls = el("div");
  controls.className = "controls";
  const maximum = Math.max(...data.cases.map((item) => decimal(item.completion)));
  const slider = el("input");
  slider.type = "range";
  slider.min = 0;
  slider.max = maximum;
  slider.step = "any";
  const firstFinish = Math.min(...finishes);
  slider.value = firstFinish;
  slider.setAttribute("aria-label", "Common clock time");
  const edge = el("select");
  edge.setAttribute("aria-label", "Queue edge");
  for (const [index, item] of data.edges.entries()) {
    const opt = el("option", `${item.id} · ${item.tail} → ${item.head}`);
    opt.value = index;
    edge.append(opt);
  }
  edge.value = Math.max(0,data.edges.findIndex(e=>e.head===data.sink));
  const graph=network(data,i=>{edge.value=i; draw();});
  const clock = el("output");
  controls.append(el("label", "Clock"), slider, clock, edge);
  const canvas = el("canvas");
  canvas.width = 880;
  canvas.height = 250;
  canvas.setAttribute("aria-label", "Cumulative arrivals by rate");
  const queue = el("canvas");
  queue.width = 880;
  queue.height = 250;
  queue.setAttribute("aria-label", "Queue backlog by rate");
  const measurements = el("dl");
  const arrivalsPlot = arrivals.map((row) => ({ label: row.label, points: row.points.map((p) => p.map(decimal)) }));
  const queuesPlot = queues.map(run=>run.map(points=>points.map(pair=>pair.map(decimal))));
  const peak = Math.max(1e-12,...queuesPlot.map(run=>Math.max(...run.map(points=>Math.max(...points.map(p=>p[1]))))));
  const inspector = el("div");
  inspector.className="inspector";
  const charts = el("div");
  charts.className="charts";
  charts.append(canvas,queue);
  const zoom=el("button","Final interval");
  zoom.setAttribute("aria-pressed",String(firstFinish<maximum));
  zoom.onclick=()=>{zoom.setAttribute("aria-pressed",String(zoom.getAttribute("aria-pressed")!=="true")); draw();};
  controls.append(zoom);
  const jump = time => {slider.value=time;zoom.setAttribute("aria-pressed","true");draw();};
  const draw = () => {
    const time = Number(slider.value);
    const index = Number(edge.value);
    const selected=data.edges[index];
    const queuePlot=queuesPlot.map(run=>({points:run[index]}));
    const focus=zoom.getAttribute("aria-pressed")==="true";
    const start=focus?Math.max(0,maximum-Math.max((maximum-firstFinish)*2,maximum*.003)):0;
    clock.textContent = time.toFixed(3);
    chart(canvas, arrivalsPlot, start, maximum, time, focus?"Final arrivals · mass by clock":"Cumulative arrivals · mass by clock",focus);
    chart(queue,queuePlot,0,maximum,time,`Queue ${selected.id} · mass by clock`,false);
    graph.groups.forEach(({group,bars,arc},k)=>{
      arc.classList.toggle("chosen",index===k);
      group.setAttribute("aria-pressed",String(index===k));
      bars.forEach((bar,j)=>bar.setAttribute("width",38*lineValue(queuesPlot[j][k],time)/peak));
    });
    inspector.replaceChildren(el("strong", `${selected.tail} → ${selected.head} · ${selected.id}`),
      el("span",`Capacity ${selected.capacity} · Free transit ${selected.delay}`));
    measurements.replaceChildren();
    for (const [i,item] of data.cases.entries()) {
      const backlog=lineValue(queuePlot[i].points,time);
      const wait=backlog/decimal(selected.capacity);
      const line=el("div");
      line.className="calc c"+i;
      line.append(el("strong",`Rate ${item.rate}`),el("span",`${lineValue(arrivalsPlot[i].points,time).toFixed(3)} arrived`),
        el("span",`Wait ${backlog.toFixed(3)} ÷ ${selected.capacity} = ${wait.toFixed(3)}`),
        el("span",`Exit ${(time+wait+decimal(selected.delay)).toFixed(3)}`));
      measurements.append(line);
    }
    if (state.studio) {
      pendingCursor={revision:state.project.revision,edge:index,clock:time};
      clearTimeout(cursorTimer);
      cursorTimer=setTimeout(publishCursor,100);
    }
  };
  measurements.className="measurements";
  const exact=el("div");
  data.cases.forEach((c,i)=>exact.append(el("p",`Rate ${c.rate} · Completion ${finishes[i]} (${c.completion})`)));
  slider.addEventListener("input", () => {
    if (Number(slider.value)<maximum-Math.max((maximum-firstFinish)*2,maximum*.003)) zoom.setAttribute("aria-pressed","false");
    draw();
  });
  edge.addEventListener("change", draw);
  const tableContainer = el("div");
  tableContainer.className = "scroll";
  const table = el("table");
  const headings = el("tr");
  for (const heading of ["Edge", "Tail", "Head", "Capacity", "Free transit"]) headings.append(el("th", heading));
  table.append(headings);
  for (const item of data.edges) {
    const row = el("tr");
    for (const value of [item.id, item.tail, item.head, item.capacity, item.delay]) row.append(el("td", value));
    table.append(row);
  }
  tableContainer.append(table);
  figure.append(controls, graph.host, inspector, measurements, charts, exact, details("Network edges", tableContainer),
    details("Exact batch clocks and route masses", el("pre", JSON.stringify(data.cases, null, 2))));
  requestAnimationFrame(draw);
  const observer=new ResizeObserver(()=>{if (figure.isConnected) draw(); else observer.disconnect();});
  observer.observe(charts);
  return figure;
}

function proof() {
  const [paper, side] = spread("proof");
  const gates = Object.keys(checkNames).slice(0, 5);
  const rail = el("div");
  rail.className = "gates";
  for (const gate of gates) {
    const line = el("div");
    const value = state.project.checks[gate];
    const status = el("span", value);
    status.className = "status " + value;
    line.append(el("span", checkNames[gate]), status);
    rail.append(line);
  }
  side.append(el("h2", "Review status"), rail);
  if (state.witness) paper.append(witnessView(state.witness));
  const reviewSections = [];
  for (const gate of gates) {
    const review = state.reviews[gate];
    if (review) reviewSections.push(details(checkNames[gate] + " receipt", rows([
      ["Reviewer", review.actor], ["Review", review.note],
      ...Object.entries(review.basis.files),
    ])));
  }
  for (const [role, label] of [["source", "Source question"], ["model", "Economic model"],
    ["target", "Theorem target"], ["solution", "Lean proof"]]) {
    const text = state.artifacts[role];
    if (!text) continue;
    const raw = role === "target" || role === "solution";
    reviewSections.push(details(label, raw ? el("pre", text) : mathText(text)));
  }
  paper.append(el("h2", "Review evidence"), ...reviewSections);
  if (!reviewSections.length) paper.append(el("p", "No evidence yet"));
}

function lessonForm(lesson) {
  const form = el("form");
  const actor = el("input");
  actor.required = true;
  actor.placeholder = "Participant ID";
  actor.setAttribute("aria-label", "Participant ID");
  const action = el("select");
  action.setAttribute("aria-label", "Lesson action");
  const body = el("textarea");
  body.required = true;
  body.maxLength = 12000;
  body.setAttribute("aria-label", "Lesson entry");
  let choices = [];
  if (lesson) {
    const stages = lesson.turns.filter((turn) => turn.action.startsWith("stage-")).length;
    const options = {
      discussion: stages < phases.length ? [["discuss", "Discuss"], [`stage-${stages + 1}`, phases[stages]]]
        : [["discuss", "Discuss"], ["recall", "Begin independent recall"]],
      "teach-back answer": [["teach-back", "Independent teach-back"], ["return", "Return to paper"]],
      "teach-back grading": [["pass", "Accept teach-back"], ["reject", "Reject teach-back"], ["return", "Return to paper"]],
      "counterfactual required": [["challenge", "Set fresh counterfactual"]],
      "counterfactual answer": [["answer", "Answer counterfactual"], ["return", "Return to paper"]],
      "counterfactual grading": [["pass", "Accept counterfactual"], ["reject", "Reject counterfactual"], ["return", "Return to paper"]],
      confirmation: [["confirm", "I understand this version"]],
      confirmed: [],
    };
    choices = options[lesson.phase];
  }
  for (const [value, label] of choices) {
    const option = el("option", label);
    option.value = value;
    action.append(option);
  }
  if (lesson && choices.length === 0) return el("p", "Version confirmed");
  form.append(actor);
  if (lesson) {
    const updateBody = () => {
      body.hidden = ["recall", "return"].includes(action.value);
      body.required = !body.hidden;
    };
    action.addEventListener("change", updateBody);
    updateBody();
    form.append(action, body);
  }
  form.append(el("button", lesson ? "Save turn" : "Start lesson"));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const payload = { actor: actor.value, revision: state.project.revision };
    if (lesson) Object.assign(payload, { lesson: lesson.id, action: action.value, body: body.hidden ? action.selectedOptions[0].textContent : body.value });
    try {
      const receipt = await request("lesson", payload);
      openedLesson = receipt.lesson;
      error.hidden = true;
      await reload();
    } catch (cause) { report(cause); }
  });
  return form;
}

function objectionForm(item) {
  const form = el("form");
  const actor = el("input");
  actor.required = true;
  actor.placeholder = "Reader ID";
  actor.setAttribute("aria-label", "Reader ID");
  const affected = el("select");
  affected.setAttribute("aria-label", "Artifact");
  for (const role of Object.keys(state.artifacts)) affected.append(el("option", role));
  const body = el("textarea");
  body.required = true;
  body.maxLength = 12000;
  body.setAttribute("aria-label", item ? "Resolution" : "Objection");
  form.append(actor);
  if (!item) form.append(affected);
  form.append(body, el("button", item ? "Resolve objection" : "File objection"));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const payload = { actor: actor.value, revision: state.project.revision, body: body.value };
    if (item) payload.number = item.id;
    else payload.affected = affected.value;
    try {
      await request("objection", payload);
      error.hidden = true;
      await reload();
    } catch (cause) { report(cause); }
  });
  return form;
}

// The lesson ledger records covered stages. These are not mastery scores.
function lessonProgress(lesson) {
  const list = el("ol");
  list.className = "coverage";
  list.setAttribute("aria-label", "Lesson stages");
  const actions = new Set(lesson.turns.map(turn => turn.action));
  for (const [index, phase] of phases.entries()) {
    const done = actions.has("stage-" + (index + 1));
    const row = el("li");
    row.append(el("span", phase), el("span", done ? "Covered" : "Pending"));
    if (done) row.className = "covered";
    list.append(row);
  }
  return list;
}

function learn() {
  const lesson = state.lessons.find((item) => item.id === openedLesson);
  const recall = lesson && isRecall.has(lesson.phase);
  tabs.hidden = Boolean(recall);
  if (recall) {
    view.classList.add("recall");
    document.body.classList.add("closed-book");
    view.append(el("h2", lesson.phase));
    if (lesson.phase === "counterfactual answer") view.append(mathText(lesson.turns.at(-1).body));
    if (lesson.phase.endsWith("grading")) view.append(mathText(lesson.turns.at(-1).body));
    view.append(lessonForm(lesson));
    return;
  }
  const [paper, side] = spread("learn");
  side.className = "lesson";
  const review = rows([
    ["Understanding", state.project.understanding],
    ["Didactic review", state.project.checks.didactic], ["Timed benchmark credit", state.project.timed_credit],
    ["Human publication approval", state.project.checks.publication], ["Open objections", state.project.objections],
  ]);
  if (state.artifacts.explanation) paper.append(mathText(state.artifacts.explanation));
  if (state.artifacts.manuscript) paper.append(details("Manuscript", mathText(state.artifacts.manuscript)));
  for (const item of state.objections) {
    const record = el("div");
    record.append(rows([
      ["Finding", item.finding], ["Artifact", item.sha256],
      ["Status", item.resolution ? item.resolution.reason : "Open"],
    ]));
    if (!item.resolution) record.append(objectionForm(item));
    paper.append(details(`Objection ${item.id} · ${item.affected}`, record));
  }
  if (Object.keys(state.artifacts).length) paper.append(details("New objection", objectionForm(null)));
  if (!paper.childElementCount) paper.append(el("h2", "Review"), review);
  side.append(el("h2", "Private lesson"));
  if (state.lessons.length) {
    const history = el("select");
    history.setAttribute("aria-label", "Lesson session");
    history.append(el("option", "New lesson"));
    history.firstChild.value = "";
    for (const item of state.lessons) {
      const opt = el("option", `${item.reader} · ${item.phase} · ${item.id.slice(0, 8)}`);
      opt.value = item.id;
      history.append(opt);
    }
    history.value = openedLesson || "";
    history.addEventListener("change", () => { openedLesson = history.value; render(); });
    side.append(history);
  }
  if (lesson) {
    side.append(lessonProgress(lesson));
    const log = el("div");
    for (const turn of lesson.turns) log.append(el("h3", `${turn.actor} · ${turn.action}`), mathText(turn.body));
    side.append(details("Private transcript", log));
  }
  if (state.artifacts.explanation && state.artifacts.manuscript) side.append(lessonForm(lesson));
  else side.append(el("p", "Awaiting explanation and manuscript"));
  if (!review.parentNode) side.append(el("h2", "Review"), review);
}

function render() {
  view.textContent = "";
  view.classList.remove("recall");
  document.body.classList.remove("closed-book");
  if (!state.project) {
    for (const result of state.public) {
      const card = el("article");
      card.className = "catalog-row";
      card.append(external(result.url, result.title), el("p", result.summary),
        el("small", `${result.field} · ${result.version} · ${result.review}`));
      if (result.fetch) {
        const facts = rows([["Clone", result.fetch.clone], ["Folder", result.fetch.folder],
          ["SHA-256", result.fetch.manifest_sha256]]);
        facts.className = "fetch";
        card.append(facts);
      }
      view.append(card);
    }
    const footer = el("footer");
    footer.className = "catalog-meta";
    footer.append(external("https://github.com/synth-laboratories/econ/tree/80584937dbb43481f3a604efb89e5ff7467acde9/solutions", "Synth Econ results"),
      el("p", state.public.length ? `${state.public.length} public results` : "No archived results in this catalog"));
    view.append(footer);
    return;
  }
  const title = document.querySelector("#question");
  title.replaceChildren();
  title.classList.toggle("long", state.question.length > 85);
  typeset(title, state.question);
  document.querySelector("#visibility").textContent = state.project.project + " · Private";
  tabs.hidden = false;
  for (const button of tabs.querySelectorAll("button")) {
    button.setAttribute("aria-current", button.dataset.view === active ? "page" : "false");
  }
  ({ research, proof, learn })[active]();
}

tabs.addEventListener("click", (event) => {
  if (event.target instanceof HTMLButtonElement) {
    active = event.target.dataset.view;
    render();
  }
});
reload().catch(report);
