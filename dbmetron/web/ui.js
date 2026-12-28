"use strict";

// Shared presentation helpers: readable numbers and axes, chart tooltips, the test lock and run summary.

// Keep about three significant digits on screen. CSV and Excel keep the recorded precision.
function num(value) {
  if (value == null || value === "" || !Number.isFinite(Number(value))) return "—";
  const size = Math.abs(value);
  return fmt(value, size >= 1000 ? 0 : size >= 10 ? 1 : size >= 1 ? 2 : 3);
}
function when(iso) {
  return new Date(iso).toLocaleString("en-GB", {
    day: "2-digit",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}
function niceStep(span, parts = 4) {
  const raw = span / parts;
  const base = 10 ** Math.floor(Math.log10(raw));
  return base * [1, 2, 2.5, 5, 10].find((n) => n * base >= raw * 0.999999);
}
function ticks(from, to, parts = 4) {
  if (!(to > from)) return [from];
  const step = niceStep(to - from, parts);
  const list = [];
  for (let i = Math.ceil(from / step - 1e-9); i * step <= to + step * 1e-6; i++)
    list.push(Number((i * step).toPrecision(12)));
  return list;
}
// Round the top of a value axis up so that every grid line has a readable label.
function axisTop(max, parts = 4) {
  if (!(max > 0)) return 1;
  const step = niceStep(max, parts);
  return Number((Math.ceil(max / step - 1e-9) * step).toPrecision(12));
}

// Charts are rebuilt as HTML strings, so their samples live here for the tooltip.
const figures = new Map();
let figureId = 0;
function registerFigure(figure) {
  if (figures.size > 400)
    for (const id of figures.keys())
      if (!document.querySelector('[data-figure="' + id + '"]')) figures.delete(id);
  figures.set(String(++figureId), figure);
  return ' data-figure="' + figureId + '"';
}
function legend(items) {
  return items
    .map((s) => '<span><i style="background:' + s.color + '"></i>' + esc(s.name) + "</span>")
    .join("");
}
function hoverChart(event) {
  const svg = event.target.closest?.("svg[data-figure]");
  const tip = $("chartTip");
  const figure = svg && figures.get(svg.dataset.figure);
  if (!figure) {
    tip.hidden = true;
    return;
  }
  const { width, left, right, min, max, series, xLabel } = figure;
  const box = svg.getBoundingClientRect();
  const at =
    min + ((((event.clientX - box.left) * width) / box.width - left) * (max - min)) / (right - left);
  const nearest = series
    .map((s) => {
      let best = null;
      for (const pair of s.values)
        if (Number.isFinite(pair[1]) && (!best || Math.abs(pair[0] - at) < Math.abs(best[0] - at)))
          best = pair;
      return { ...s, best };
    })
    .filter((s) => s.best);
  if (!nearest.length) return;
  const x = nearest.reduce((a, b) => (Math.abs(b.best[0] - at) < Math.abs(a.best[0] - at) ? b : a))
    .best[0];
  // Nodes are sampled at slightly different moments. Ignore series that have no reading near the cursor.
  const reach = Math.max((max - min) / 40, 5.5);
  tip.innerHTML =
    "<strong>" +
    esc(xLabel) +
    " · " +
    num(x) +
    "</strong>" +
    nearest
      .filter((s) => Math.abs(s.best[0] - x) <= reach)
      .map(
        (s) =>
          '<div><i style="background:' +
          s.color +
          '"></i><span>' +
          esc(s.name) +
          "</span><b>" +
          num(s.best[1]) +
          "</b></div>",
      )
      .join("");
  tip.hidden = false;
  const size = tip.getBoundingClientRect();
  const beside = event.clientX + 16;
  tip.style.left =
    (beside + size.width > innerWidth - 8 ? Math.max(8, event.clientX - size.width - 16) : beside) +
    "px";
  tip.style.top = Math.max(8, Math.min(innerHeight - size.height - 8, event.clientY + 14)) + "px";
}
document.addEventListener("pointermove", hoverChart);
document.addEventListener("pointerdown", hoverChart);
document.addEventListener("scroll", () => ($("chartTip").hidden = true), true);

const glossary = [
  ["Throughput (ops/s)", "Database operations completed per second. Higher is better."],
  ["p99 (ms)", "99 of every 100 operations finished within this time. Lower is better."],
  [
    "Median and worst p99",
    "YCSB reports a p99 for each interval. The median is the typical interval and the worst is the slowest one.",
  ],
  ["Errors", "Operations that failed. A run with errors needs a closer look before you use it."],
  ["CPU, RAM and network", "Usage of the whole Linux host, including other processes."],
  ["GC time", "Time the Cassandra JVM spent collecting memory. Long collections can raise p99."],
  [
    "Pending compactions",
    "Merges of data files waiting to run. A growing queue means that the disk cannot keep up with writes.",
  ],
  [
    "Live SSTables",
    "Size of the active data files on disk. Beyond the RAM size, more reads reach the disk.",
  ],
  [
    "Dataset coverage",
    "Share of the loaded records that were requested at least once. A low value means that the test used only a part of the data.",
  ],
  [
    "Time to steady state",
    "Time until throughput stays within 10% of its final level. Use a warmup at least this long.",
  ],
  [
    "Client saturation",
    "The higher of CPU and network use on the YCSB machine. From 80%, the client may be the limit instead of Cassandra.",
  ],
  [
    "Node imbalance",
    "How far the busiest node is above the mean of all nodes. 0% means equal work. Needs two or more nodes.",
  ],
  [
    "Speedup and scaling efficiency",
    "Throughput compared with the smallest cluster. 100% efficiency means that twice the nodes give twice the throughput.",
  ],
];
function fillGlossary() {
  for (const el of document.querySelectorAll(".glossary"))
    el.innerHTML =
      "<summary>How to read these numbers</summary><dl>" +
      glossary.map(([k, v]) => "<div><dt>" + esc(k) + "</dt><dd>" + esc(v) + "</dd></div>").join("") +
      "</dl>";
}

function workloadName(t) {
  return t.workload === "custom"
    ? mixDescription(t)
    : schema.test.workload.options[t.workload] || t.workload;
}
function summaryRows(t) {
  const rates = t.sweep_rates || [t.target];
  const sizes = t.dataset_sizes || [t.gb];
  const runs = rates.length * sizes.length * Number(t.repetitions || 1);
  const coverage = t.dataset_passes != null;
  const timed = !coverage && t.execution_mode !== "operations";
  const limits = [
    t.operation_count && !coverage ? fmt(t.operation_count, 0) + " operations" : "",
    timed ? durationText(Number(t.before)) : "",
    coverage ? fmt(t.dataset_passes, 0) + " full pass(es)" : "",
  ].filter(Boolean);
  const rows = [
    ["Workload", workloadName(t)],
    ["Key order", t.access_order || t.distribution],
    ["Dataset", sizes.map((n) => fmt(n)).join(", ") + " GB"],
    ["Mode", modeNames[t.execution_mode] || "Time-based"],
    [
      "Target",
      rates.map((n) => (Number(n) ? fmt(n, 0) : "Maximum")).join(", ") +
        (rates.some(Number) ? " ops/s" : ""),
    ],
    [
      "Threads",
      t.thread_mode === "automatic"
        ? "Automatic · calibrated first"
        : "Load " + fmt(t.load_threads, 0) + " · Benchmark " + fmt(t.threads, 0),
    ],
    ["Warmup", durationText(Number(t.warmup))],
    ["Measured per run", limits.join(" or ")],
    ["Runs", fmt(runs, 0)],
  ];
  if (t.load_retries != null) rows.push(["Load retries per insert", fmt(t.load_retries, 0)]);
  if (t.rf != null) rows.splice(3, 0, ["Replication", "RF " + t.rf + (t.cl ? " · " + t.cl : "")]);
  if (t.execution_mode === "time" || t.execution_mode === "sweep")
    rows.push(["Warmup and measurement", durationText(runs * (Number(t.warmup) + Number(t.before)))]);
  return rows;
}
// The form is rebuilt for each database and connection mode.
let formReady = false;
function renderSummary() {
  if (!formReady) return;
  const running = held() ? job.test : null;
  $("summaryTitle").textContent = running ? "Running now" : "Your next run";
  $("summaryLock").hidden = !held();
  $("est").hidden = held();
  // A job without test settings, such as a recording, has nothing to list here.
  const source = held() ? running : test();
  $("runSummary").innerHTML = source
    ? summaryRows(source)
        .map(([k, v]) => "<div><dt>" + esc(k) + "</dt><dd>" + esc(v) + "</dd></div>")
        .join("")
    : "";
}

// One lock for every page. The controller enforces the same rule for all browsers.
let starting = false;
let finished = null;
const held = () => busy || starting;
const pageTitle = document.title;

function noteStatus(next) {
  if (next.status === "running") finished = null;
  else if (busy) finished = { status: next.status, title: next.title, results: !!next.run_id };
}
async function requestCancel() {
  if (
    job.kind !== "recording" &&
    !confirm(
      "Cancel the running job?\n\n" +
        (job.title || "Job") +
        " will stop and its results will stay incomplete. Operations already started on the nodes may continue.",
    )
  )
    return;
  await api("cancel", {});
}
function renderLock() {
  const bar = $("lockBar"),
    locked = held(),
    percent = locked ? seriesPercent() : null;
  bar.hidden = !locked && !finished;
  document.body.classList.toggle("locked", locked);
  document.title =
    (locked
      ? (percent == null ? "" : fmt(percent, 0) + "% · ") + (job.title || "Starting") + " · "
      : finished
        ? label[finished.status] + " · "
        : "") + pageTitle;
  if (bar.hidden) return;
  bar.className = locked ? "" : finished.status;
  $("lockIcon").hidden = !locked;
  $("lockTitle").textContent = locked
    ? busy
      ? job.title + " running · settings locked"
      : "Starting · settings locked"
    : finished.title + " · " + label[finished.status];
  const left = job.timing?.remaining_s;
  $("lockDetail").textContent = locked
    ? [
        job.batch ? "Run " + job.batch.index + " of " + job.batch.total : "",
        label[job.phase],
        percent == null ? "" : fmt(percent, 0) + "%",
        left > 0 ? "about " + durationText(left) + " left" + (job.batch ? " in this run" : "") : "",
      ]
        .filter(Boolean)
        .join(" · ") || "The settings unlock when the job finishes."
    : finished.status === "done"
      ? "Settings are unlocked."
      : "Settings are unlocked. Check the job log in Monitor.";
  $("lockProgress").hidden = percent == null;
  if (percent != null) $("lockProgress").value = percent;
  $("lockMonitor").hidden = !$("monitor").hidden || (!locked && finished.status === "done");
  $("lockResults").hidden = locked || !finished.results || !$("results").hidden;
  $("lockDismiss").hidden = locked;
  const cancel = $("lockCancel");
  cancel.hidden = !busy || !$("monitor").hidden;
  cancel.disabled = $("cancel").disabled;
  cancel.textContent = $("cancel").textContent;
}
function bindLock() {
  $("lockCancel").onclick = () => $("cancel").click();
  $("lockDismiss").onclick = () => {
    finished = null;
    renderLock();
  };
}

function kpiTiles() {
  const rows = job.series,
    now = rows.at(-1) || {};
  const scope = rows.filter((r) => r.phase === now.phase);
  const span = rows.length >= 720 ? "last hour" : "this phase";
  const tiles = [];
  const mean = scope.reduce((sum, r) => sum + r.ops, 0) / scope.length;
  tiles.push(["Throughput", now.ops, "ops/s", "Average " + num(mean) + " · " + span]);
  for (const op of opKeys) {
    const key = op + "_p99_ms";
    if (now[key] == null) continue;
    const worst = Math.max(...scope.map((r) => r[key] ?? 0));
    tiles.push([operations[op] + " p99", now[key], "ms", "Worst " + num(worst) + " ms · " + span]);
  }
  const errors = scope.reduce((sum, r) => sum + (r.errors || 0), 0);
  tiles.push([
    "Errors",
    now.errors,
    "latest interval",
    fmt(errors, 0) + " in total · " + span,
    errors > 0,
  ]);
  for (const [key, title] of [
    ["cpu_pct", "CPU"],
    ["ram_pct", "RAM"],
  ]) {
    const hosts = Object.values(job.latest).filter((r) => r[key] != null);
    if (!hosts.length) continue;
    const top = hosts.reduce((a, b) => (b[key] > a[key] ? b : a));
    tiles.push([
      title + " · all nodes",
      hosts.reduce((sum, r) => sum + r[key], 0) / hosts.length,
      "%",
      "Highest " + fmt(top[key], 0) + "% · " + top.node,
      top[key] >= 90,
    ]);
  }
  return tiles
    .map(
      ([title, value, unit, note, alert]) =>
        '<div class="' +
        (alert ? "alert" : "") +
        '"><span>' +
        esc(title) +
        "</span><strong>" +
        num(value) +
        " <small>" +
        esc(unit) +
        "</small></strong><em>" +
        esc(note) +
        "</em></div>",
    )
    .join("");
}

const runHeads = [
  "Started",
  "Workload",
  "Dataset",
  "Cluster",
  "Threads",
  "Target",
  "Throughput",
  "p99",
  "Errors",
  "Status",
];
function runCellList(m, state) {
  const t = m.test || {},
    p = m.result?.phases?.before;
  const kind = { calibration: "Thread calibration", recording: "Host recording", join: "Managed join" }[
    m.kind
  ];
  const topology =
    m.kind === "join"
      ? "+ " + m.peer?.name
      : t.action === "add"
        ? "+ " + t.node
        : t.action === "remove"
          ? "− " + t.node
          : "";
  const nodes = m.nodes?.length;
  const cell = (main, sub = "") => esc(main) + (sub ? "<em>" + esc(sub) + "</em>" : "");
  const latencies = opKeys
    .filter((k) => p?.[k + "_p99_median_ms"] != null)
    .map(
      (k) => "<span>" + num(p[k + "_p99_median_ms"]) + " ms <em>" + esc(operations[k]) + "</em></span>",
    );
  const cells = [
    cell(
      m.started ? when(m.started) : m.id,
      m.elapsed_s != null ? "Took " + durationText(m.elapsed_s) : "",
    ),
    cell(
      kind || (t.workload ? workloadName(t) : m.database),
      [
        kind ? "" : modeNames[t.execution_mode],
        m.batch ? "Repetition " + m.batch.repetition : "",
        t.note,
      ]
        .filter(Boolean)
        .join(" · "),
    ),
    cell(t.gb && !kind ? fmt(t.gb) + " GB" : "—"),
    cell(
      nodes ? nodes + (nodes === 1 ? " node" : " nodes") : "—",
      [topology, t.rf ? "RF " + t.rf : "", t.cl].filter(Boolean).join(" · "),
    ),
    cell(t.threads && !kind ? fmt(t.threads, 0) : "—"),
    cell(!t.workload || kind ? "—" : Number(t.target) ? fmt(t.target, 0) + " ops/s" : "Maximum"),
    p?.ops_mean != null ? "<b>" + num(p.ops_mean) + "</b> ops/s" : "—",
    latencies.join("") || "—",
    p?.errors != null
      ? '<span class="' + (p.errors ? "warn" : "") + '">' + fmt(p.errors, 0) + "</span>"
      : "—",
    '<span class="' + (state === "Completed" ? "tag" : "warn") + '">' + esc(state) + "</span>",
  ];
  return cells;
}
function runCells(m, state) {
  return joinCells(runCellList(m, state));
}
function joinCells(cells) {
  return cells
    .map((html, i) => '<span class="cell"><small>' + runHeads[i] + "</small>" + html + "</span>")
    .join("");
}
function runHeader() {
  return (
    '<div class="runHead" aria-hidden="true">' +
    runHeads.map((h) => "<span>" + h + "</span>").join("") +
    "</div>"
  );
}
