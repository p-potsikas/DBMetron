"use strict";

const gigabytes = (bytes) => (bytes == null ? "—" : fmt(bytes / 1e9, 2));
const stageNames = { calibration: "Calibration", load: "Load", warmup: "Warmup", run: "Run" };
const stageOrder = Object.keys(stageNames);

// Replace the content only when it changed, and keep opened details open.
function refill(id, html) {
  const box = $(id);
  if (box.dataset.html === html) return;
  const open = !!box.querySelector("details[open]");
  box.dataset.html = box.innerHTML = html;
  if (open) box.querySelector("details")?.setAttribute("open", "");
}

function nodeSpaceTable(nodes, live) {
  return table(
    [
      "Node · GB",
      "Free at start",
      live ? "Free now" : "Free at end",
      "Used since start",
      "Cassandra data",
      "Disk size",
    ],
    Object.entries(nodes).map(([name, n]) => [
      name,
      gigabytes(n.start),
      gigabytes(n.free),
      n.free == null ? "—" : gigabytes(n.start - n.free),
      gigabytes(n.data),
      gigabytes(n.total),
    ]),
  );
}
const spaceNote =
  "Free at start is the first reading of the run, after any cleaning and calibration. Used since start covers everything on the same disk, including commit logs and compaction. Cassandra data is the size of the live SSTables of the benchmark table, so recent writes that are still in memory are missing.";

function datasetText(d, rf) {
  const lines = [];
  if (d.loaded_gb != null)
    lines.push(fmt(d.loaded_gb, 2) + " of " + fmt(d.target_gb) + " GB loaded in this run");
  if (d.inserted_gb) lines.push(fmt(d.inserted_gb, 3) + " GB inserted during Run");
  lines.push(fmt(d.records, 0) + " records");
  return (
    lines.join(" · ") +
    ". Logical size, before " +
    (rf ? "replication (RF " + rf + ")" : "replication") +
    " and compression."
  );
}

function storagePanel() {
  const s = job.storage;
  const nodes = s?.nodes || {};
  const d = s?.dataset;
  const known = Object.keys(nodes).length > 0;
  $("storagePanel").hidden = !d && !known;
  if (!d && !known) return;
  let html = "";
  if (d) {
    // Without a Load phase in a measured run, YCSB works on an earlier dataset.
    const reused = d.loaded_gb == null && !!job.series.length;
    const created = (d.loaded_gb || 0) + d.inserted_gb;
    html +=
      '<div class="bigFigure"><strong>' +
      fmt(created, 2) +
      " GB</strong><span>" +
      (reused ? "created in this run" : "of " + fmt(d.target_gb) + " GB created") +
      "</span></div>";
    if (!reused)
      html +=
        '<progress max="100" aria-label="Dataset created" value="' +
        Math.min(100, (100 * (d.loaded_gb || 0)) / d.target_gb) +
        '"></progress>';
    html +=
      '<p class="mut">' +
      esc(
        (reused ? "The existing " + fmt(d.target_gb) + " GB dataset is reused. " : "") +
          datasetText(d, job.test?.rf),
      ) +
      "</p>";
  }
  for (const [name, n] of Object.entries(nodes)) {
    if (n.free != null && n.free < 0.1 * n.total)
      html += '<p class="warn">' + esc(name) + " · Less than 10% of the disk is free.</p>";
    if (busy && Object.hasOwn(job.errors, name))
      html += '<p class="warn">' + esc(name) + " · Monitoring was interrupted. Last known values.</p>";
  }
  if (known) html += nodeSpaceTable(nodes, busy) + '<p class="mut">' + spaceNote + "</p>";
  else
    html +=
      '<p class="mut">' +
      (mode === "ip" && !cfg.cluster.ssh_user
        ? "Enable SSH monitoring in Infrastructure to see the free space of each node."
        : busy
          ? "Waiting for the first reading of the nodes. It arrives when Load or Run starts."
          : "No disk reading recorded.") +
      "</p>";
  $("storageInfo").textContent = known && busy ? "Live · every 5 seconds" : "";
  refill("storageBody", html);
}

function storageReport(s) {
  const nodes = s?.nodes || {};
  if (!s || (!s.dataset && !Object.keys(nodes).length)) return "";
  let html = "<h3>Data and disk space</h3>";
  if (s.dataset) html += "<p>" + esc(datasetText(s.dataset)) + "</p>";
  if (Object.keys(nodes).length)
    html += nodeSpaceTable(nodes, false) + '<p class="mut">' + spaceNote + "</p>";
  return html;
}

function stageText(name, s) {
  return (
    stageNames[name] +
    " · " +
    fmt(s.threads, 0) +
    " threads · " +
    (s.target ? fmt(s.target, 0) + " target ops/s" : "no target rate")
  );
}

// The properties come from the command line of each YCSB process.
function propertyTable(stages) {
  const names = stageOrder.filter((k) => stages[k]);
  if (!names.length) return "";
  const keys = [...new Set(names.flatMap((k) => Object.keys(stages[k].properties)))].sort();
  const row = (title, read) => [title, ...names.map((k) => read(stages[k]) ?? "—")];
  return (
    "<details><summary>All YCSB properties</summary>" +
    table(
      ["Setting", ...names.map((k) => stageNames[k])],
      [
        row("threads", (s) => s.threads),
        row("target (ops/s)", (s) => s.target || "unlimited"),
        row("binding", (s) => s.binding),
        row("workload class", (s) => s.workload),
        row("Java heap", (s) => s.java_heap),
        ...keys.map((key) => row(key, (s) => s.properties[key])),
      ],
    ) +
    "</details>"
  );
}

// One run of a series uses one size and one target.
const singleRun = (t) => ({ ...t, sweep_rates: null, dataset_sizes: null, repetitions: 1 });

function ycsbPanel() {
  const stages = job.ycsb || {};
  const current = Object.keys(stages).at(-1);
  $("ycsbPanel").hidden = !job.test && !current;
  if (!job.test && !current) return;
  $("ycsbInfo").textContent = current
    ? (busy ? "Running · " : "Last · ") + stageText(current, stages[current])
    : "YCSB has not started yet";
  const rows = job.test ? summaryRows(singleRun(job.test)).filter(([k]) => k !== "Runs") : [];
  refill(
    "ycsbBody",
    '<dl class="settingsList">' +
      rows.map(([k, v]) => "<div><dt>" + esc(k) + "</dt><dd>" + esc(v) + "</dd></div>").join("") +
      "</dl>" +
      propertyTable(stages),
  );
}

function ycsbReport(m) {
  const stages = m.ycsb || {};
  const names = stageOrder.filter((k) => stages[k]);
  if (!names.length) return "";
  return (
    "<h3>YCSB settings</h3>" +
    names.map((k) => "<p>" + esc(stageText(k, stages[k])) + "</p>").join("") +
    propertyTable(stages)
  );
}
