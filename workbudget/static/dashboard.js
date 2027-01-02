"use strict";

const TOKEN = document.querySelector('meta[name="token"]').content;
const LIVE_MS = 2000;
const HISTORY_MS = 60000;
const CONFIRM_MS = 4000;
const NOTICE_MS = 8000;
const ENOUGH_RUNS = 5;
const SVG = "http://www.w3.org/2000/svg";

const RUNNING = { key: "running", name: "Running", color: "var(--blue)" };
const WAITING = { key: "waiting", name: "Waiting", color: "var(--orange)" };
const OUTCOMES = [
  { key: "at_once", name: "Started at once", color: "var(--blue)" },
  { key: "waited", name: "Waited first", color: "var(--orange)" },
  { key: "skipped", name: "Skipped the queue", color: "var(--aqua)" },
  { key: "not_started", name: "Did not start", color: "var(--yellow)" },
];

const BLOCKER_NAMES = { "the user's pause to end": "Held by your pause" };

const view = { hours: 24, group: "owners", history: null, live: null, rows: new Map() };
const byId = (id) => document.getElementById(id);

// ---- Building and wording -------------------------------------------------

function element(tag, properties = {}, ...children) {
  const node = Object.assign(document.createElement(tag), properties);
  node.append(...children);
  return node;
}

function shape(tag, attributes, text) {
  const node = document.createElementNS(SVG, tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  if (text !== undefined) node.textContent = text;
  return node;
}

function duration(seconds) {
  const whole = Math.round(seconds);
  if (whole < 60) return `${whole}s`;
  const minutes = Math.round(whole / 60);
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  return hours >= 10 || minutes % 60 === 0 ? `${Math.round(minutes / 60)}h` : `${hours}h ${minutes % 60}m`;
}

const count = (number) => number.toLocaleString();
const plural = (number, noun) => `${count(number)} ${noun}${number === 1 ? "" : "s"}`;
const memorySize = (mib) => (mib < 1024 ? `${mib} MiB` : `${(mib / 1024).toFixed(1)} GiB`);
const share = (part, whole) => (whole ? `${Math.round((100 * part) / whole)}%` : "–");
const cause = (blocker) => BLOCKER_NAMES[blocker] || sentence(blocker);
const sentence = (text) => text.charAt(0).toUpperCase() + text.slice(1);
const clock = (time) =>
  new Date(time * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
const day = (time) =>
  new Date(time * 1000).toLocaleDateString([], { weekday: "short", day: "numeric", month: "short" });
const moment = (time) => (view.hours <= 24 ? clock(time) : `${day(time)}, ${clock(time)}`);

// ---- Talking to the server --------------------------------------------------

async function request(path, options) {
  const response = await fetch(path, options);
  const answer = await response.json();
  if (!response.ok) throw Object.assign(new Error(answer.error), { status: response.status });
  return answer;
}

async function change(path, data = {}) {
  try {
    await request(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-WorkBudget-Token": TOKEN },
      body: JSON.stringify(data),
    });
  } catch (error) {
    if (error.status === 403) return location.reload(); // The server restarted with a new token.
    announce(error.status ? error.message : "The dashboard server did not answer.");
  }
  return refreshLive();
}

let noticeTimer;
function announce(text) {
  clearTimeout(noticeTimer);
  byId("notice").textContent = text;
  byId("notice").hidden = false;
  noticeTimer = setTimeout(showStandingNotice, NOTICE_MS);
}

function showStandingNotice() {
  clearTimeout(noticeTimer);
  noticeTimer = undefined;
  const older = view.live && !view.live.controllable;
  byId("notice").hidden = !older;
  byId("notice").textContent = older
    ? "Controls are off because this queue runs an older version of WorkBudget. The analytics are complete."
    : "";
}

// ---- Live queue -------------------------------------------------------------

async function refreshLive() {
  try {
    view.live = await request("/api/live");
  } catch (error) {
    setState("lost", error.status ? error.message : "No answer. Is the dashboard still running?");
    return;
  }
  drawState(view.live);
  drawMeters(view.live);
  drawJobs(view.live);
  drawSettings(view.live);
  if (!noticeTimer) showStandingNotice();
}

function setState(state, text) {
  byId("state").dataset.state = state;
  if (byId("state").textContent !== text) byId("state").textContent = text;
}

function drawState(live) {
  const waiting = live.jobs.filter((job) => !job.started && job.place !== "background").length;
  if (live.paused) {
    setState("paused", live.pause_end ? `Paused until ${clock(live.pause_end)}` : "Paused until you resume");
  } else {
    const running = live.jobs.filter((job) => job.started).length;
    setState("open", `${running} running, ${waiting} waiting`);
  }
  byId("pause-controls").hidden = live.paused;
  byId("resume").hidden = !live.paused;
  for (const button of document.querySelectorAll("[data-pause]")) button.disabled = !live.controllable;
}

function drawMeters(live) {
  const used = live.total_mib - live.free_mib;
  const memory = (100 * used) / live.total_mib;
  setMeter("cpu", live.cpu, `${live.cpu}% of ${live.processors} threads`);
  setMeter("memory", memory, `${memorySize(used)} of ${memorySize(live.total_mib)}`);
}

function setMeter(id, percent, text) {
  byId(id).value = percent;
  byId(id).dataset.level = percent >= 92 ? "high" : "";
  byId(`${id}-text`).textContent = percent >= 92 ? `${text}, nearly full` : text;
}

function describeState(job) {
  if (job.request === "stop") return ["Stopping"];
  if (job.request === "start" && !job.started) return ["Starting"];
  if (job.place === "background") {
    return job.started ? ["Running in the background"] : ["Waiting in the background"];
  }
  if (job.started) {
    const left = job.left === null ? "" : `about ${duration(job.left)} left`;
    return [job.place === "override" ? "Running, skipped the queue" : "Running", left];
  }
  if (job.place === "joining") return ["Waiting", "shares the result of a run in progress"];
  return [job.request === "next" ? "Waiting, next in line" : "Waiting",
    cause(job.blocker || "")];
}

function describeUse(job) {
  if (!job.started) return [`needs ${memorySize(job.reserved_mib)}`];
  const memory = job.used_mib === null ? `${memorySize(job.reserved_mib)} reserved` : memorySize(job.used_mib);
  return [memory, job.threads === null ? "" : `${job.threads.toFixed(1)} threads`];
}

function fill(cell, [main, more]) {
  const text = `${main}\n${more || ""}`;
  if (cell.dataset.text === text) return;
  cell.dataset.text = text;
  cell.replaceChildren(main);
  if (more) cell.append(element("span", { className: "more", textContent: more }));
}

function createRow(job) {
  const ask = (wanted) => () => change("/api/job", { id: job.id, request: wanted });
  const row = {
    state: element("td"),
    time: element("td", { className: "number" }),
    use: element("td", { className: "number" }),
    start: element("button", { type: "button", textContent: "Start now", onclick: ask("start"),
      title: "Start this job now, even if the slots or memory are full" }),
    next: element("button", { type: "button", textContent: "Move to front", onclick: ask("next"),
      title: "Start this job before the others, once it fits" }),
    stop: confirmed(ask("stop")),
  };
  row.node = element("tr", {},
    element("td", {}, element("strong", { textContent: job.owner }), element("small", { textContent: job.label })),
    row.state, row.time, row.use,
    element("td", { className: "actions" }, row.start, row.next, row.stop));
  return row;
}

/** A button that stops work asks once more before it acts. */
function confirmed(act) {
  const button = element("button", { type: "button" });
  let timer;
  const settle = () => {
    clearTimeout(timer);
    timer = undefined;
    button.classList.remove("danger");
    button.textContent = button.dataset.label;
  };
  button.onclick = () => {
    if (timer) {
      settle();
      act();
      return;
    }
    button.classList.add("danger");
    button.textContent = button.dataset.sure;
    timer = setTimeout(settle, CONFIRM_MS);
  };
  button.relabel = (label, sure) => {
    Object.assign(button.dataset, { label, sure });
    if (!timer) button.textContent = label;
  };
  return button;
}

function drawJobs(live) {
  const body = byId("jobs").tBodies[0];
  const place = (job) => (job.started ? 0 : job.request === "next" ? 1 : 2);
  const jobs = [...live.jobs].sort((a, b) => place(a) - place(b) || a.id - b.id);
  const present = new Set(jobs.map((job) => job.id));
  for (const [id, row] of view.rows) {
    if (!present.has(id)) {
      row.node.remove();
      view.rows.delete(id);
    }
  }
  jobs.forEach((job, index) => {
    if (!view.rows.has(job.id)) view.rows.set(job.id, createRow(job));
    const row = view.rows.get(job.id);
    fill(row.state, describeState(job));
    fill(row.time, job.started ? [duration(job.ran), `waited ${duration(job.waited)}`] : [duration(job.waited)]);
    fill(row.use, describeUse(job));
    row.start.hidden = row.next.hidden = job.started || !job.steerable;
    row.next.disabled = Boolean(job.request);
    row.start.disabled = job.request === "start" || job.request === "stop";
    row.stop.hidden = !job.steerable;
    row.stop.disabled = job.request === "stop";
    row.stop.relabel(job.started ? "Stop" : "Cancel", job.started ? "Stop this job?" : "Cancel this job?");
    // Moving a row that is already in place would drop the keyboard focus.
    if (body.rows[index] !== row.node) body.insertBefore(row.node, body.rows[index] || null);
  });
  byId("jobs").hidden = !jobs.length;
  byId("no-jobs").hidden = Boolean(jobs.length);
  const names = live.tasks.map((task) =>
    task.failures ? `${task.name} (${plural(task.failures, "failure")}, will retry)` : task.name);
  byId("tasks").textContent = names.length ? `Background tasks pending: ${names.join(", ")}.` : "";
}

// ---- Settings ---------------------------------------------------------------

function prepareSettings() {
  byId("settings").onsubmit = (event) => event.preventDefault();
  for (const block of document.querySelectorAll("[data-setting]")) {
    const name = block.dataset.setting;
    const input = byId(name);
    const save = (value) => {
      input.dataset.edited = "";
      change("/api/setting", { name, value });
    };
    const apply = element("button", { type: "button", className: "primary", textContent: "Apply", hidden: true,
      onclick: () => save(input.type === "number" ? Number(input.value) : input.value) });
    const reset = element("button", { type: "button", textContent: "Reset", hidden: true, onclick: () => save(null) });
    input.after(apply, reset);
    input.oninput = () => {
      input.dataset.edited = "yes";
      apply.hidden = input.value === "" || !input.checkValidity();
    };
    input.onkeydown = (event) => {
      if (event.key === "Enter" && !apply.hidden) apply.click();
    };
    block.update = (setting, controllable) => {
      input.disabled = !controllable || !setting.available;
      if (setting.highest !== null) input.max = setting.highest;
      if (!input.dataset.edited) {
        input.value = setting.current;
        apply.hidden = true;
      }
      reset.hidden = !setting.changed;
      reset.title = `Return to the configured value, ${setting.configured}`;
    };
  }
}

function drawSettings(live) {
  for (const block of document.querySelectorAll("[data-setting]")) {
    block.update(live.settings[block.dataset.setting], live.controllable);
  }
}

// ---- Impact -----------------------------------------------------------------

async function refreshHistory() {
  const hours = view.hours;
  try {
    const history = await request(`/api/history?hours=${hours}`);
    if (hours !== view.hours) return; // Another period was chosen meanwhile.
    view.history = history;
    drawHistory();
  } catch (error) {
    if (error.status) announce(error.message);
  }
}

function drawHistory() {
  const history = view.history;
  if (!history) return;
  drawVerdict(history);
  drawTiles(history);
  drawTimeline(history.timeline);
  drawOutcomes(history.timeline);
  drawSlowdown(history.slowdown);
  drawBlockers(history.blockers);
  drawGroups(history[view.group]);
  const { sooner, sooner_jobs: jobs } = history.impact;
  byId("packing-result").textContent = "Starts extra jobs when their measured use fits."
    + (jobs ? ` In this period it would have started ${plural(jobs, "job")} sooner, saving about ${duration(sooner)} of waiting.` : "");
}

function drawVerdict({ impact }) {
  const nothing = !impact.jobs && !impact.waited;
  byId("impact-title").textContent = nothing ? "No jobs finished in this period" : verdict(impact);
  byId("impact-detail").textContent = nothing ? "" : explain(impact);
  byId("balance").hidden = nothing || !impact.measured;
  const longest = Math.max(impact.waited, impact.avoided, impact.lost, 1);
  byId("balance").replaceChildren(
    balanceRow("Waiting in the queue", impact.waited, longest, "var(--orange)"),
    balanceRow("Slowdown avoided, estimated", Math.max(0, impact.avoided), longest, "var(--blue)"),
    balanceRow("Slowdown not avoided, estimated", impact.lost, longest, "var(--neutral)"));
}

function verdict({ waited, avoided, measured }) {
  const cost = `Jobs waited ${duration(waited)} in the queue.`;
  if (!measured) return cost;
  return avoided < 60
    ? `${cost} That spared them almost no slowdown.`
    : `${cost} That spared them about ${duration(avoided)} of slowdown.`;
}

function explain(impact) {
  const parts = [];
  if (!impact.measured) {
    parts.push("There are too few repeated commands yet to estimate what that prevented.");
  }
  if (impact.skipped) {
    parts.push(`${count(impact.skipped)} of ${plural(impact.jobs, "job")} skipped the queue.`);
    if (impact.admitted) {
      parts.push(`They ran beside ${impact.skipped_beside.toFixed(1)} other jobs on average, and queued jobs beside ${impact.admitted_beside.toFixed(1)}.`);
    }
  }
  return parts.join(" ");
}

function balanceRow(name, seconds, longest, color) {
  const plot = shape("svg", { role: "img", "aria-label": `${name}: ${duration(seconds)}` });
  const part = (82 * seconds) / longest;
  plot.append(
    shape("rect", { x: 0, y: 3, width: `${Math.max(part, 0.3)}%`, height: 16, rx: 4, fill: color }),
    shape("text", { class: "value", x: `${part}%`, dx: 10, y: 16 }, duration(seconds)));
  return element("div", {}, element("span", { textContent: name }), plot);
}

function drawTiles({ impact, background }) {
  const tile = (name, value, detail) => element("div", {}, element("dt", { textContent: name }),
    element("dd", { textContent: value }), element("dd", { textContent: detail }));
  const merged = view.live ? `, ${count(view.live.merged)} repeat requests merged since install` : "";
  byId("tiles").replaceChildren(
    tile("Jobs run", count(impact.jobs), `${duration(impact.run)} of work`),
    tile("Queued jobs that started at once", share(impact.no_wait, impact.admitted),
      impact.admitted ? `9 in 10 waited ${duration(Math.max(1, impact.long_wait))} or less` : ""),
    tile("Skipped the queue", share(impact.skipped, impact.jobs), "with an override or started by hand"),
    tile("Did not start", count(impact.deferred + impact.timeouts),
      `${count(impact.deferred)} sent away for now, ${count(impact.timeouts)} timed out`),
    tile("Background runs", count(background.jobs), `${duration(background.run)}${merged}`));
}

// ---- Charts -----------------------------------------------------------------

/** The part of a figure that is redrawn. The table below it keeps its open state. */
function plotArea(id) {
  const figure = byId(id);
  let area = figure.querySelector(".plot");
  if (!area) {
    area = element("div", { className: "plot" });
    figure.append(area, element("details", {}, element("summary", { textContent: "Show as a table" }),
      element("div", { className: "scroll" }, element("table", {}, element("thead"), element("tbody")))));
  }
  return area;
}

function fillTable(table, headings, rows) {
  const cell = (tag) => (value, index) =>
    element(tag, { textContent: value, className: index ? "number" : "" });
  table.tHead.replaceChildren(element("tr", {}, ...headings.map(cell("th"))));
  table.tBodies[0].replaceChildren(...rows.map((row) => element("tr", {}, ...row.map(cell("td")))));
}

function setTable(id, headings, rows) {
  fillTable(byId(id).querySelector("details table"), headings, rows);
}

function empty(area, text) {
  area.replaceChildren(element("p", { className: "empty", textContent: text }));
}

function legend(series) {
  return element("div", { className: "legend" }, ...series.map(({ name, color }) => {
    const entry = element("span", { textContent: name });
    entry.style.setProperty("--key", color);
    return entry;
  }));
}

function ticks(highest) {
  const rough = Math.max(highest, 1) / 4;
  const size = 10 ** Math.floor(Math.log10(rough));
  const step = Math.max(1, [1, 2, 5, 10].find((n) => n * size >= rough) * size);
  const marks = [];
  for (let value = 0; value < highest + step; value += step) marks.push(value);
  return marks;
}

function frame(area, height, highest, label) {
  const width = Math.max(area.clientWidth, 260);
  const box = { left: 34, right: width - 8, top: 10, bottom: height - 26 };
  const plot = shape("svg", { viewBox: `0 0 ${width} ${height}`, height, role: "img", "aria-label": label });
  const marks = ticks(highest);
  const y = (value) => box.bottom - ((box.bottom - box.top) * value) / marks.at(-1);
  for (const mark of marks) {
    plot.append(
      shape("line", { x1: box.left, x2: box.right, y1: y(mark), y2: y(mark), stroke: mark ? "var(--grid)" : "var(--axis)" }),
      shape("text", { x: box.left - 8, y: y(mark) + 4, "text-anchor": "end" }, count(mark)));
  }
  return { plot, box, y, width };
}

function timeAxis(plot, box, buckets, x) {
  const room = Math.max(2, Math.floor((box.right - box.left) / 90));
  const daily = view.hours > 24;
  const starts = buckets.map((bucket) => bucket.start)
    .filter((time) => !daily || new Date(time * 1000).getHours() === 0);
  const every = Math.ceil(starts.length / room);
  starts.filter((_, index) => index % every === 0).forEach((time) => {
    const anchor = x(time) < box.left + 24 ? "start" : x(time) > box.right - 30 ? "end" : "middle";
    plot.append(shape("text", { x: x(time), y: box.bottom + 19, "text-anchor": anchor }, daily ? day(time) : clock(time)));
  });
}

/** Columns have a rounded top and stand square on whatever is below them. */
function column(x, y, width, height, fill, rounded) {
  const r = rounded ? Math.min(4, width / 2, height) : 0;
  return shape("path", { fill, d: `M${x} ${y + height}V${y + r}q0 ${-r} ${r} ${-r}h${width - 2 * r}q${r} 0 ${r} ${r}V${y + height}Z` });
}

function drawTimeline(buckets) {
  const area = plotArea("timeline");
  const series = [RUNNING, WAITING];
  const highest = Math.max(...buckets.flatMap((bucket) => series.map(({ key }) => bucket[key])));
  const { plot, box, y } = frame(area, 230, highest, "Average jobs running and waiting over time");
  const [from, to] = [buckets[0].start, buckets.at(-1).end];
  const x = (time) => box.left + ((box.right - box.left) * (time - from)) / (to - from);
  const middle = (bucket) => x((bucket.start + bucket.end) / 2);
  timeAxis(plot, box, buckets, x);
  for (const { key, color } of series) {
    const points = buckets.map((bucket) => `${middle(bucket)} ${y(bucket[key])}`);
    plot.append(
      shape("path", { d: `M${middle(buckets[0])} ${box.bottom}L${points.join("L")}L${middle(buckets.at(-1))} ${box.bottom}Z`, fill: color, opacity: 0.1 }),
      shape("path", { d: `M${points.join("L")}`, fill: "none", stroke: color, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" }));
  }
  const cursor = shape("line", { y1: box.top, y2: box.bottom, stroke: "var(--axis)", visibility: "hidden" });
  plot.append(cursor);
  hoverBuckets(plot, buckets, x, (bucket) => {
    cursor.setAttribute("visibility", bucket ? "visible" : "hidden");
    if (!bucket) return null;
    cursor.setAttribute("x1", middle(bucket));
    cursor.setAttribute("x2", middle(bucket));
    return [period(bucket), ...series.map(({ key, name, color }) => [`${name}: ${bucket[key].toFixed(1)}`, color]),
      [`Background: ${bucket.background.toFixed(1)}`]];
  });
  area.replaceChildren(legend(series), plot);
  setTable("timeline", ["Period", "Running", "Waiting", "Background"], buckets.map((bucket) =>
    [period(bucket), bucket.running.toFixed(1), bucket.waiting.toFixed(1), bucket.background.toFixed(1)]));
}

const period = ({ start, end }) => `${moment(start)} to ${clock(end)}`;

function drawOutcomes(buckets) {
  const area = plotArea("outcomes");
  const total = (bucket) => OUTCOMES.reduce((sum, { key }) => sum + bucket[key], 0);
  const { plot, box, y } = frame(area, 220, Math.max(...buckets.map(total)), "How jobs started over time");
  const band = (box.right - box.left) / buckets.length;
  const width = Math.min(24, Math.max(2, band - 2));
  const x = (time) => box.left + band * buckets.findIndex((bucket) => time < bucket.end);
  timeAxis(plot, box, buckets, x);
  buckets.forEach((bucket, index) => {
    const used = OUTCOMES.filter(({ key }) => bucket[key]);
    let below = 0;
    used.forEach(({ key, color }, position) => {
      const top = y(below + bucket[key]);
      const gap = position ? 2 : 0;
      const height = Math.max(1, y(below) - top - gap);
      plot.append(column(box.left + band * index + (band - width) / 2, top, width, height, color, position === used.length - 1));
      below += bucket[key];
    });
  });
  hoverBuckets(plot, buckets, null, (bucket) => bucket && [period(bucket),
    ...OUTCOMES.map(({ key, name, color }) => [`${name}: ${count(bucket[key])}`, color])], box);
  area.replaceChildren(legend(OUTCOMES), plot);
  setTable("outcomes", ["Period", ...OUTCOMES.map(({ name }) => name)], buckets.map((bucket) =>
    [period(bucket), ...OUTCOMES.map(({ key }) => count(bucket[key]))]));
}

function drawSlowdown(levels) {
  const area = plotArea("slowdown");
  const name = ({ beside }) => (beside === 0 ? "Alone" : beside === levels.length - 1 ? `${beside}+ others` : plural(beside, "other"));
  const times = ({ ratio }) => (ratio === null ? "–" : `${ratio.toFixed(1)}×`);
  const known = levels.filter(({ runs }) => runs >= ENOUGH_RUNS);
  setTable("slowdown", ["Beside", "Run time", "Runs compared"],
    levels.map((entry) => [name(entry), times(entry), count(entry.runs)]));
  if (known.length < 2) {
    empty(area, "This needs more repeated runs of the same commands.");
    return;
  }
  const { plot, box, y } = frame(area, 244, Math.max(...known.map(({ ratio }) => ratio)), "Run time by number of jobs alongside");
  const band = (box.right - box.left) / levels.length;
  levels.forEach((entry, index) => {
    const center = box.left + band * (index + 0.5);
    plot.append(shape("text", { x: center, y: box.bottom + 19, "text-anchor": "middle" }, band < 62 ? name(entry).split(" ")[0] : name(entry)));
    const enough = entry.runs >= ENOUGH_RUNS;
    if (enough) plot.append(column(center - 12, y(entry.ratio), 24, box.bottom - y(entry.ratio), "var(--blue)", true));
    plot.append(shape("text", { class: "value", x: center, y: (enough ? y(entry.ratio) : box.bottom) - 7, "text-anchor": "middle" },
      enough ? times(entry) : "–"));
  });
  hoverBuckets(plot, levels, null, (entry) => entry && [name(entry),
    [entry.runs >= ENOUGH_RUNS ? `${times(entry)} the run time alone` : "Too few runs to compare"],
    [`From ${plural(entry.runs, "run")}`]], box);
  area.replaceChildren(plot);
}

function drawBlockers(rows) {
  const area = plotArea("blockers");
  setTable("blockers", ["Waited for", "Time", "Jobs"],
    rows.map(({ blocker, waited, jobs }) => [cause(blocker), duration(waited), count(jobs)]));
  if (!rows.length) {
    empty(area, "No job waited in this period.");
    return;
  }
  const shown = rows.slice(0, 6);
  const width = Math.max(area.clientWidth, 260);
  const plot = shape("svg", { viewBox: `0 0 ${width} ${shown.length * 40}`, height: shown.length * 40, role: "img", "aria-label": "Waiting time by cause" });
  shown.forEach(({ blocker, waited, jobs }, index) => {
    const length = Math.max(2, ((width - 70) * waited) / shown[0].waited);
    const top = index * 40;
    const bar = shape("path", { fill: "var(--orange)", d: `M0 ${top + 20}h${length - Math.min(4, length)}q4 0 4 4v4q0 4 -4 4h${Math.min(4, length) - length}Z` });
    const target = shape("rect", { x: 0, y: top, width, height: 38, fill: "transparent" });
    plot.append(shape("text", { class: "value", x: 0, y: top + 14 }, cause(blocker)), bar,
      shape("text", { x: length + 8, y: top + 30 }, duration(waited)), target);
    target.onpointermove = (event) => showTip(event, [cause(blocker), [`${duration(waited)} over ${plural(jobs, "job")}`]]);
    target.onpointerleave = hideTip;
  });
  area.replaceChildren(plot);
}

function drawGroups(rows) {
  fillTable(byId("groups").querySelector("table"),
    [view.group === "owners" ? "Session" : "Command", "Jobs", "Waited", "Ran", "Typical run", "Skipped queue", "Failed"],
    rows.map((row) => [row.name, count(row.jobs), duration(row.waited), duration(row.run),
      row.typical === null ? "–" : duration(row.typical), count(row.skipped), count(row.failed)]));
}

// ---- Tooltips ---------------------------------------------------------------

function hoverBuckets(plot, buckets, x, describe, box) {
  plot.onpointermove = (event) => {
    const area = plot.getBoundingClientRect();
    const at = event.clientX - area.left;
    const index = x
      ? buckets.findIndex((bucket) => at < x(bucket.end))
      : Math.floor(((at - box.left) / (box.right - box.left)) * buckets.length);
    const bucket = buckets[Math.min(Math.max(index < 0 ? buckets.length - 1 : index, 0), buckets.length - 1)];
    showTip(event, describe(bucket));
  };
  plot.onpointerleave = () => {
    describe(null);
    hideTip();
  };
}

function showTip(event, [title, ...lines]) {
  const tip = byId("tip");
  tip.replaceChildren(element("strong", { textContent: title }), ...lines.map(([text, color]) => {
    const line = element("span", { textContent: text });
    if (color) {
      line.dataset.key = "";
      line.style.setProperty("--key", color);
    }
    return line;
  }));
  tip.hidden = false;
  const beyond = event.clientX + 16 + tip.offsetWidth > innerWidth;
  tip.style.left = `${Math.max(8, beyond ? event.clientX - tip.offsetWidth - 16 : event.clientX + 16)}px`;
  tip.style.top = `${Math.min(event.clientY + 14, innerHeight - tip.offsetHeight - 8)}px`;
}

function hideTip() {
  byId("tip").hidden = true;
}

// ---- Start ------------------------------------------------------------------

function choose(attribute, value) {
  for (const button of document.querySelectorAll(`[data-${attribute}]`)) {
    button.setAttribute("aria-pressed", String(button.dataset[attribute] === String(value)));
  }
}

function start() {
  for (const button of document.querySelectorAll("[data-pause]")) {
    button.onclick = () => change("/api/pause", { minutes: button.dataset.pause ? Number(button.dataset.pause) : null });
  }
  byId("resume").onclick = () => change("/api/resume");
  for (const button of document.querySelectorAll("[data-hours]")) {
    button.onclick = () => {
      view.hours = Number(button.dataset.hours);
      choose("hours", view.hours);
      refreshHistory();
    };
  }
  for (const button of document.querySelectorAll("[data-group]")) {
    button.onclick = () => {
      view.group = button.dataset.group;
      choose("group", view.group);
      if (view.history) drawGroups(view.history[view.group]);
    };
  }
  choose("hours", view.hours);
  choose("group", view.group);
  prepareSettings();
  let width = innerWidth;
  addEventListener("resize", () => {
    if (innerWidth !== width) drawHistory();
    width = innerWidth;
  });
  const whenVisible = (refresh) => () => document.hidden || refresh();
  setInterval(whenVisible(refreshLive), LIVE_MS);
  setInterval(whenVisible(refreshHistory), HISTORY_MS);
  document.addEventListener("visibilitychange", () => {
    whenVisible(refreshLive)();
    whenVisible(refreshHistory)();
  });
  refreshLive().then(refreshHistory);
}

start();
