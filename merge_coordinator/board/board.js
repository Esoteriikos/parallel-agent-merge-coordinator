// Turns the events of a run into one screen. Everything from a run is set as text, never as HTML.
"use strict";

const $ = (id) => document.getElementById(id);
const SIGNS = { working: "▶", waiting: "○", testing: "◐", merged: "✓", held: "■", failed: "✕" };
const FINAL = new Set(["merged", "held", "failed"]);
const PURPOSES = {
  base: "base branch alone", together: "together", search: "searching for the culprit: first",
  alone: "alone", pair: "as a pair", partner: "searching for the partner:",
};
const EXPLAIN = {
  textual: "Git cannot merge these files without conflict markers.",
  structural: "Both tasks changed the same function, class or name.",
  reference: "One task uses what the other removed or changed the arguments of.",
  behavioural: "Each passes the tests alone. Merged together they fail.",
  self: "The task fails the tests by itself.",
};

const view = { run: "", pair: "", task: "", q: "", state: "", sort: "order", down: "" };
let runs = [], command = "mergecoord", repo = "", model = null, position = 0, runState = "", following = "";
let showAll = false, problem = "";

// --- small helpers ---

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node && key !== "list" && !key.startsWith("aria")) node[key] = value;
    else node.setAttribute(key, value);
  }
  for (const child of children.flat()) if (child != null) node.append(child);
  return node;
}

const seconds = (s) => {
  if (s < 60) return `${s.toFixed(1)} s`;
  const whole = Math.floor(s);
  return s < 3600 ? `${Math.floor(whole / 60)}m ${whole % 60}s`
    : `${Math.floor(whole / 3600)}h ${Math.floor((whole % 3600) / 60)}m`;
};
const count = (n, one, many = one + "s") => `${n} ${n === 1 ? one : many}`;
const pairKey = (a, b) => [a, b].sort().join("|");
const lastPart = (ref) => ref.split("::").pop().split(".").pop();
const stateLabel = (s) => el("span", { class: `state ${s}` }, `${SIGNS[s] || ""} ${s}`.trim());

function readView() {
  const given = new URLSearchParams(location.hash.slice(1));
  for (const key of Object.keys(view)) view[key] = given.get(key) ?? (key === "sort" ? "order" : "");
}
function saveView() {
  const kept = Object.entries(view).filter(([k, v]) => v && !(k === "sort" && v === "order"));
  history.replaceState(null, "", "#" + new URLSearchParams(kept));
}

// --- events to state ---

function newModel() {
  return { started: null, tasks: new Map(), tests: [], pairs: new Map(), log: [], end: 0, finished: null, error: "" };
}

function move(m, id, state, t) {
  const task = m.tasks.get(id);
  if (!task || task.state === state) return;
  task.spans.at(-1).to = t;
  task.spans.push({ state, from: t, to: null });
  task.state = state;
}

function addConflict(m, conflict, holds) {
  if (!conflict.partner) return;
  const key = pairKey(conflict.task, conflict.partner);
  const pair = m.pairs.get(key) || { key, a: conflict.partner, b: conflict.task, conflicts: [], holds: false };
  if (!pair.conflicts.some((c) => c.kind === conflict.kind)) pair.conflicts.push(conflict);
  pair.holds ||= holds;
  m.pairs.set(key, pair);
}

function apply(m, e) {
  m.end = Math.max(m.end, e.t);
  const say = (text, tasks = [], state = "") => m.log.push({ t: e.t, text, tasks, state });
  switch (e.type) {
    case "run_started":
      m.started = e;
      e.tasks.forEach((task, i) => m.tasks.set(task.id, {
        ...task, order: i + 1, state: "waiting", spans: [{ state: "waiting", from: e.t, to: null }],
        files: [], symbols: [], diff: [], conflicts: [], waitsFor: [], error: "", tries: 1,
      }));
      say(`${e.command} started with ${count(e.tasks.length, "task")}`);
      break;
    case "agent_started":
      move(m, e.task, "working", e.t);
      say(`${e.task} started working`, [e.task], "working");
      break;
    case "agent_retry":
      m.tasks.get(e.task).tries = e.attempt + 1;
      say(`${e.task} try ${e.attempt} did not work: ${e.problem.split("\n")[0]}`, [e.task], "working");
      break;
    case "agent_finished":
      move(m, e.task, "waiting", e.t);
      say(`${e.task} finished its edit`, [e.task], "waiting");
      break;
    case "agent_failed":
      m.tasks.get(e.task).error = e.error;
      move(m, e.task, "failed", e.t);
      say(`${e.task} failed: ${e.error.split("\n")[0]}`, [e.task], "failed");
      break;
    case "change":
      Object.assign(m.tasks.get(e.task), { files: e.files, symbols: e.symbols, diff: e.diff, commit: e.commit });
      break;
    case "conflict":
      addConflict(m, e, e.holds);
      say(`${e.kind} conflict: ${e.task} and ${e.partner}`, [e.task, e.partner], "");
      break;
    case "waiting":
      m.tasks.get(e.task).waitsFor = e.partners;
      say(`${e.task} waits for ${e.partners.join(", ")}`, [e.task], "waiting");
      break;
    case "test_started": {
      m.tests.push({ ...e, from: e.t, to: null, passed: null });
      for (const id of e.tasks || []) if (!FINAL.has(m.tasks.get(id)?.state)) move(m, id, "testing", e.t);
      say(`test run ${e.n} started: ${testName(e)}`, e.tasks || [], "testing");
      break;
    }
    case "test_finished": {
      const run = m.tests.find((r) => r.n === e.n);
      Object.assign(run, { passed: e.passed, seconds: e.seconds, failures: e.failures, output: e.output, to: e.t });
      for (const id of run.tasks || []) if (m.tasks.get(id)?.state === "testing") move(m, id, "waiting", e.t);
      say(`test run ${e.n} ${e.passed ? "passed" : "failed"} in ${seconds(e.seconds)}`, run.tasks || [], "testing");
      break;
    }
    case "merged":
      for (const id of e.tasks) move(m, id, "merged", e.t);
      say(`merged ${e.tasks.join(", ")}`, e.tasks, "merged");
      break;
    case "held": {
      const task = m.tasks.get(e.task);
      task.conflicts = e.conflicts;
      for (const c of e.conflicts) addConflict(m, c, true);
      move(m, e.task, "held", e.t);
      say(`held ${e.task}: ${reason(task)}`, [e.task], "held");
      break;
    }
    case "run_finished":
      m.finished = e;
      say(`finished in ${seconds(e.seconds)}`);
      break;
    case "run_failed":
      m.error = e.error;
      say(`run failed: ${e.error.split("\n")[0]}`);
      break;
  }
}

function testName(run) {
  const again = run.again ? "again, " : "";
  if (!run.tasks?.length) return again + (PURPOSES[run.purpose] || "integration branch");
  if (run.purpose === "together" && run.tasks.length === 1) return `${again}${run.tasks[0]} on the branch`;
  return `${again}${PURPOSES[run.purpose] || ""} ${run.tasks.join(", ")}`;
}

function reason(task) {
  if (task.error) return task.error.split("\n")[0];
  if (task.conflicts.length)
    return task.conflicts.map((c) => c.partner ? `${c.kind} conflict with ${c.partner}` : EXPLAIN[c.kind] || c.kind).join("; ");
  if (task.waitsFor.length && !FINAL.has(task.state)) return `waits for ${task.waitsFor.join(", ")}`;
  return task.tries > 1 ? `took ${task.tries} tries` : "";
}

// --- drawing ---

const now = () => runState === "live" && model.started
  ? Math.max(model.end, (Date.now() - Date.parse(model.started.started_at)) / 1000) : model.end;
const settled = (task) => FINAL.has(task.state) ? task.spans.at(-1).from : now();

function shows(task) {
  return (!view.q || task.id.toLowerCase().includes(view.q.toLowerCase())) && (!view.state || task.state === view.state);
}
const filtering = () => Boolean(view.q || view.state);

function draw() {
  const focused = document.activeElement?.dataset?.key;
  const ready = Boolean(model?.started);
  $("board").hidden = !ready;
  const notice = $("notice");
  notice.className = problem || model?.error ? "problem" : "";
  notice.textContent = problem || (model?.error ? `The run failed: ${model.error}` : "")
    || (!runs.length ? `No runs recorded yet. Start one with: ${command} run REPO --tasks tasks.json` : "")
    || (!ready ? "Loading the run…" : model.started.note);
  notice.hidden = !notice.textContent;
  drawRuns();
  if (!ready) return;
  const tasks = [...model.tasks.values()];
  const chosen = view.pair ? model.pairs.get(view.pair) : null;
  drawFacts(tasks);
  drawAgents(tasks, chosen);
  drawPairs(chosen);
  drawTests();
  drawEvents();
  drawDetail(chosen);
  if (focused) document.querySelector(`[data-key="${CSS.escape(focused)}"]`)?.focus({ preventScroll: true });
}

function drawRuns() {
  const select = $("run");
  const wanted = runs.map((r) => `${r.id}${r.state}`).join();
  if (select.dataset.shown !== wanted) {
    select.replaceChildren(...runs.map((r) =>
      el("option", { value: r.id }, `${r.command || "run"} ${r.started_at.replace("T", " ").slice(0, 19)} UTC, ${r.state}`)));
    select.dataset.shown = wanted;
  }
  select.value = following;
  select.disabled = !runs.length;
  $("status").replaceChildren(runState ? el("span", { class: `state ${runState}` },
    `${{ live: "●", finished: "✓", failed: "✕", stopped: "■" }[runState]} ${runState}`) : "");
}

function drawFacts(tasks) {
  const of = (state) => tasks.filter((t) => t.state === state).length;
  const facts = [
    ["repository", model.started.repo.split(/[\\/]/).pop()],
    ["merged", `${of("merged")} of ${tasks.length}`], ["held", of("held")], ["failed", of("failed")],
    ["test runs", model.tests.length], ["elapsed", seconds(now())],
    ["branch", `${model.started.base} → ${model.started.integration_branch}`],
  ];
  $("facts").replaceChildren(...facts.map(([k, v]) => el("div", {}, el("dt", {}, k), el("dd", {}, String(v)))));
}

// The end of the lane is kept free for the sign of the final state.
const place = (part) => `${part * 95}%`;

function lane(total, spans, end, label, key) {
  const node = el("div", { class: "lane", tabIndex: 0, role: "img", "aria-label": label, "data-tip": label, "data-key": key });
  for (const span of spans) {
    const piece = el("i", { class: span.look });
    piece.style.left = place(span.from / total);
    piece.style.width = place(Math.max(0, (span.to ?? end) - span.from) / total);
    node.append(piece);
  }
  return node;
}

function drawAgents(tasks, chosen) {
  const total = Math.max(now(), 0.1);
  const value = { order: (t) => t.order, id: (t) => t.id, state: (t) => t.state, time: settled }[view.sort] || ((t) => t.order);
  const rows = tasks.filter(shows).sort((a, b) => (value(a) > value(b) ? 1 : value(a) < value(b) ? -1 : a.order - b.order) * (view.down ? -1 : 1));
  $("shown").textContent = filtering() ? `${rows.length} of ${tasks.length} shown` : "";
  for (const th of document.querySelectorAll("#agents th[data-sort]")) {
    if (th.dataset.sort === view.sort) th.setAttribute("aria-sort", view.down ? "descending" : "ascending");
    else th.removeAttribute("aria-sort");
  }
  $("agents").tBodies[0].replaceChildren(...rows.map((task) => {
    const spans = task.spans.filter((s) => !FINAL.has(s.state)).map((s) => ({ ...s, look: s.state }));
    const said = task.spans.map((s) => FINAL.has(s.state) ? `${s.state} at ${seconds(s.from)}`
      : `${s.state} ${seconds(s.from)} to ${s.to === null ? "now" : seconds(s.to)}`).join("\n");
    const bar = lane(total, spans, now(), said, `lane-${task.id}`);
    if (FINAL.has(task.state)) {
      const end = el("b", { class: `state ${task.state}` }, SIGNS[task.state]);
      end.style.left = place(settled(task) / total);
      bar.append(end);
    }
    const names = task.symbols.map((s) => s.split("::").pop());
    const selected = task.id === view.task || chosen && (chosen.a === task.id || chosen.b === task.id);
    const long = (text, tip) => el("td", {}, text && el("span", { "data-tip": tip, tabIndex: 0, "data-key": `${tip.slice(0, 40)}-${task.id}` }, text));
    return el("tr", { class: selected ? "selected" : "" },
      el("td", { class: "quiet" }, String(task.order)),
      el("td", {}, el("button", { class: "pick", type: "button", "data-key": `task-${task.id}`, "data-tip": task.description || task.id,
        "aria-pressed": String(task.id === view.task), onclick: () => choose({ task: task.id }) }, task.id)),
      el("td", {}, stateLabel(task.state)),
      el("td", { class: "num" }, seconds(settled(task))),
      el("td", {}, bar),
      long(task.files.map((f) => f.split("/").pop()).join(", "), task.files.join("\n")),
      long(names.length ? `${names.length}: ${names.join(", ")}` : "", task.symbols.join("\n")),
      long(reason(task), [reason(task), ...task.conflicts.flatMap((c) => c.details)].join("\n")));
  }), ...(rows.length ? [] : [el("tr", {}, el("td", { colSpan: 8, class: "quiet" }, "No agent matches the filter."))]));

  const tests = model.tests.map((r) => ({ from: r.from, to: r.to, look: r.passed === null ? "testing" : r.passed ? "passed" : "bad" }));
  const said = model.tests.map((r) => `run ${r.n} ${r.passed === null ? "running" : r.passed ? "passed" : "failed"}: ${seconds(r.from)} to ${r.to === null ? "now" : seconds(r.to)}`).join("\n");
  const axis = el("div", { class: "axis", "aria-hidden": "true" }, [0, 0.25, 0.5, 0.75, 1].map((part) => {
    const tick = el("span", {}, seconds(total * part));
    tick.style.left = place(part);
    return tick;
  }));
  $("agents").tFoot.replaceChildren(el("tr", {},
    el("td"), el("td", { class: "quiet" }, "test runs"), el("td"), el("td"),
    el("td", {}, lane(total, tests, now(), said || "no test run yet", "lane-tests"), axis), el("td", { colSpan: 3 })));
}

function drawPairs(chosen) {
  const pairs = [...model.pairs.values()].filter((p) => !filtering() || [p.a, p.b].some((id) => shows(model.tasks.get(id))))
    .sort((x, y) => y.holds - x.holds);
  $("pairs").tBodies[0].replaceChildren(...pairs.map((p) => el("tr", { class: p === chosen ? "selected" : "" },
    el("td", {}, el("button", { class: "pick", type: "button", "data-key": `pair-${p.key}`, "aria-pressed": String(p === chosen),
      onclick: () => choose({ pair: p.key }) }, `${p.a} and ${p.b}`)),
    el("td", {}, p.conflicts.map((c) => c.kind).join(", "), p.holds ? "" : el("div", { class: "quiet" }, "tests decide")),
    el("td", {}, p.conflicts.flatMap((c) => c.details.slice(0, 3)).map((d) => el("div", {}, d))))),
  ...(pairs.length ? [] : [el("tr", {}, el("td", { colSpan: 3, class: "quiet" }, filtering() ? "None for this filter." : "None found."))]));
}

function drawTests() {
  $("tests").tBodies[0].replaceChildren(...model.tests.map((r) => {
    const result = r.passed === null ? el("span", { class: "state testing" }, "◐ running")
      : r.passed ? el("span", { class: "passed" }, "✓ passed") : el("span", { class: "failed" }, "✕ failed");
    return el("tr", {}, el("td", { class: "num" }, String(r.n)),
      el("td", {}, testName(r), r.passed === false && el("details", {}, el("summary", {}, r.failures[0] || "output"), el("pre", { class: "output", tabIndex: 0 }, r.output)) || null),
      el("td", {}, result), el("td", { class: "num" }, seconds(r.passed === null ? now() - r.from : r.seconds)));
  }));
}

function drawEvents() {
  const lines = model.log.filter((l) => !filtering()
    || (view.q ? l.tasks.some((id) => id.toLowerCase().includes(view.q.toLowerCase())) : true) && (view.state ? l.state === view.state : true));
  const list = $("events");
  const following = list.scrollTop + list.clientHeight >= list.scrollHeight - 4;
  list.replaceChildren(...lines.map((l) => el("li", {}, el("time", {}, seconds(l.t)), el("span", {}, l.text))),
    ...(lines.length ? [] : [el("li", { class: "quiet" }, el("span"), "None for this filter.")]));
  if (following && runState === "live") list.scrollTop = list.scrollHeight;
}

// --- the selected pair or task ---

function hunksOf(task) {
  return task.diff.flatMap((file) => {
    const hunks = [];
    for (const line of file.diff.split("\n")) {
      if (line.startsWith("@@")) hunks.push({ path: file.path, place: line, lines: [], cut: file.cut });
      else if (hunks.length) hunks.at(-1).lines.push(line);
    }
    return hunks.length ? hunks : [{ path: file.path, place: "no text to show", lines: [], cut: file.cut }];
  });
}

function relevant(hunks, conflicts) {
  const names = new Set(), paths = new Set();
  for (const c of conflicts) for (const detail of c.details) {
    const refs = c.kind === "textual" || c.kind === "structural" || c.kind === "reference" ? [...detail.matchAll(/([^\s,]+)::([\w.]+)/g)] : [];
    for (const [, place, name] of refs) { names.add(lastPart(name)); if (c.kind === "structural") paths.add(place); }
    if (c.kind === "textual") paths.add(detail);
  }
  const word = names.size ? new RegExp(`(?<![\\w])(${[...names].join("|")})(?![\\w])`) : null;
  const inPath = (h) => !paths.size || paths.has(h.path);
  const named = word ? hunks.filter((h) => inPath(h) && (h.lines.some((l) => /^[+-]/.test(l) && word.test(l)) || paths.size && word.test(h.place))) : [];
  const picked = named.length ? named : paths.size ? hunks.filter(inPath) : hunks;
  return { picked: picked.length ? picked : hunks, word };
}

function marked(text, word) {
  if (!word) return [text];
  const parts = [];
  for (let rest = text; ;) {
    const hit = rest.match(word);
    if (!hit) return [...parts, rest];
    parts.push(rest.slice(0, hit.index), el("mark", {}, hit[0]));
    rest = rest.slice(hit.index + hit[0].length);
  }
}

function drawDiff(hunks, word, label) {
  const inner = el("div");
  let path = "";
  for (const hunk of hunks) {
    if (hunk.path !== path) inner.append(el("div", { class: "file" }, path = hunk.path));
    const [, before, after, where] = hunk.place.match(/^@@ -(\d+)\S* \+(\d+)\S* @@ ?(.*)$/) || [];
    inner.append(el("div", { class: "place" }, before ? `line ${after}${where ? `, ${where}` : ""}` : hunk.place));
    let a = Number(before), b = Number(after);
    hunk.lines.forEach((line, i) => {
      if (line.startsWith("\\") || line === "" && i === hunk.lines.length - 1) return;
      const kind = line[0] === "+" ? "add" : line[0] === "-" ? "del" : "";
      const number = kind === "del" ? a++ : (kind || a++, b++);
      inner.append(el("span", { class: `row ${kind}` }, el("span", { class: "no" }, String(number)), line.slice(0, 1) || " ", marked(line.slice(1), kind ? word : null)));
    });
  }
  if (hunks.some((h) => h.cut)) inner.append(el("div", { class: "place" }, "A long diff was shortened here. The branch has all of it."));
  return el("div", { class: "diff", tabIndex: 0, role: "region", "aria-label": label }, inner);
}

function side(task, conflicts) {
  const all = hunksOf(task);
  const { picked, word } = conflicts ? relevant(all, conflicts) : { picked: all, word: null };
  const hidden = all.length - picked.length;
  return el("div", { class: "side" },
    el("div", { class: "head" }, el("h3", {}, task.id), stateLabel(task.state), el("span", { class: "quiet" }, task.description)),
    all.length ? drawDiff(showAll ? all : picked, word, `Changes of ${task.id}`) : el("p", { class: "quiet" }, "No changes recorded yet."),
    hidden ? el("button", { type: "button", "data-key": `all-${task.id}`, onclick: () => { showAll = !showAll; draw(); } },
      showAll ? "Show only what matters here" : `Show ${count(hidden, "other change")}`) : null);
}

const quoted = (text) => /^[\w@%+=:,.\/\\-]+$/.test(text) ? text : /[$`]/.test(text) ? `'${text}'` : `"${text}"`;

function nextSteps(task) {
  if (task.state !== "held" && task.state !== "failed") return null;
  const kinds = task.conflicts.map((c) => c.kind);
  const repair = kinds.some((k) => k !== "structural");
  const run = (verb) => `${command} ${verb} ${quoted(repo || model.started.repo)} ${quoted(task.id)}`;
  const line = (label, text) => [el("span", {}, label), el("code", { tabIndex: 0 }, text),
    el("button", { type: "button", "data-key": `copy-${text}`, "aria-label": `Copy: ${text}`, onclick: (e) => copy(text, e.currentTarget) }, "Copy")];
  return el("div", { class: "next" },
    ...(task.state === "held" ? line(repair ? `Repair it on branch ${task.branch}, commit, then land ${task.id}:` : `Land ${task.id} if both edits belong together:`, run("land")) : []),
    ...line(`Drop ${task.id}:`, run("drop")));
}

function drawDetail(pair) {
  const box = $("detail");
  const scroll = [...box.querySelectorAll(".diff")].map((d) => [d.scrollTop, d.scrollLeft]);
  if (pair) {
    const [a, b] = [model.tasks.get(pair.a), model.tasks.get(pair.b)];
    box.replaceChildren(
      el("h2", { id: "h-detail" }, `${pair.a} and ${pair.b}: ${pair.conflicts.map((c) => c.kind).join(" and ")} conflict`),
      ...pair.conflicts.map((c) => el("p", {}, `${EXPLAIN[c.kind] || c.explanation} `, el("span", { class: "quiet" }, c.details.slice(0, 5).join("; ")))),
      ...[a, b].map(nextSteps).filter(Boolean),
      el("div", { class: "sides" }, side(a, pair.conflicts), side(b, pair.conflicts)));
  } else if (model.tasks.has(view.task)) {
    const task = model.tasks.get(view.task);
    box.replaceChildren(el("h2", { id: "h-detail" }, `Task ${task.id}`),
      ...(task.error ? [el("pre", { class: "output", tabIndex: 0 }, task.error)] : []),
      ...task.conflicts.map((c) => el("p", {}, `${c.kind}${c.partner ? ` conflict with ${c.partner}` : ""}. ${EXPLAIN[c.kind] || c.explanation} `, el("span", { class: "quiet" }, c.details.join("; ")))),
      nextSteps(task) || "", el("div", { class: "sides one" }, side(task, null)));
  } else {
    box.replaceChildren(el("h2", { id: "h-detail" }, "Selected"), el("p", { class: "quiet" }, "Pick a task or a pair to see its changes."));
  }
  // Keep the place when drawing again. The first time, go to the first line that matters.
  [...box.querySelectorAll(".diff")].forEach((d, i) => {
    if (scroll[i]) [d.scrollTop, d.scrollLeft] = scroll[i];
    else {
      const line = d.querySelector("mark")?.closest(".row");
      if (line) d.scrollTop = Math.max(0, line.offsetTop - d.offsetTop - d.clientHeight / 2);
    }
  });
}

// --- input ---

function choose(what) {
  showAll = false;
  Object.assign(view, { pair: "", task: "" }, what);
  $("detail").replaceChildren();
  saveView();
  draw();
}

async function copy(text, button) {
  const before = button.textContent;
  try { await navigator.clipboard.writeText(text); button.textContent = "Copied"; }
  catch { button.textContent = "Select the text to copy it"; }
  setTimeout(() => { button.textContent = before; }, 1500);
}

$("q").addEventListener("input", (e) => { view.q = e.target.value; saveView(); draw(); });
$("state").addEventListener("change", (e) => { view.state = e.target.value; saveView(); draw(); });
$("run").addEventListener("change", (e) => { Object.assign(view, { run: e.target.value, pair: "", task: "" }); saveView(); poll(); });
$("link").addEventListener("click", (e) => {
  const full = new URLSearchParams(location.hash.slice(1));
  full.set("run", following);
  copy(`${location.origin}/#${full}`, e.currentTarget);
});
for (const th of document.querySelectorAll("#agents th[data-sort]"))
  th.firstElementChild.addEventListener("click", () => {
    view.down = view.sort === th.dataset.sort && !view.down ? "1" : "";
    view.sort = th.dataset.sort;
    saveView();
    draw();
  });
window.addEventListener("hashchange", () => { readView(); showInputs(); poll(); });
const showInputs = () => { $("q").value = view.q; $("state").value = view.state; };

function tip(target) {
  const box = $("tip");
  const text = target?.closest?.("[data-tip]")?.dataset.tip;
  box.hidden = !text;
  if (!text) return;
  box.textContent = text;
  const at = target.closest("[data-tip]").getBoundingClientRect();
  box.style.left = `${Math.max(6, Math.min(at.left, innerWidth - box.offsetWidth - 6))}px`;
  box.style.top = `${at.bottom + box.offsetHeight + 8 < innerHeight ? at.bottom + 4 : Math.max(4, at.top - box.offsetHeight - 4)}px`;
}
document.addEventListener("mouseover", (e) => tip(e.target));
document.addEventListener("focusin", (e) => tip(e.target.matches(":focus-visible") ? e.target : null));
document.addEventListener("focusout", () => tip(null));
document.addEventListener("keydown", (e) => { if (e.key === "Escape") tip(null); });
document.addEventListener("scroll", () => tip(null), true);

// --- following the run ---

async function ask(path) {
  const response = await fetch(path);
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || response.statusText);
  return body;
}

let timer = 0, turn = 0;
async function poll() {
  clearTimeout(timer);
  const mine = ++turn;
  try {
    const listed = await ask("/api/runs");
    if (mine !== turn) return;
    ({ runs, command, repo } = listed);
    const wanted = view.run && runs.some((r) => r.id === view.run) ? view.run : runs[0]?.id || "";
    if (wanted !== following) { following = wanted; model = newModel(); position = 0; runState = ""; showAll = false; }
    problem = view.run && !runs.some((r) => r.id === view.run) && runs.length ? `Run ${view.run} is not here. Showing the latest.` : "";
    if (following && !(runState && runState !== "live" && model.log.length && runState !== "stopped")) {
      const got = await ask(`/api/run?id=${encodeURIComponent(following)}&from=${position}`);
      if (mine !== turn) return;
      got.events.forEach((e) => apply(model, e));
      position = got.next;
      runState = got.state;
      if (!view.pair && !view.task) view.pair = [...model.pairs.values()].sort((a, b) => b.holds - a.holds)[0]?.key || "";
    }
  } catch (error) {
    if (mine !== turn) return;
    problem = `Cannot read the run: ${error.message}. Trying again.`;
  }
  draw();
  timer = setTimeout(poll, 1000);
}

readView();
showInputs();
poll();
