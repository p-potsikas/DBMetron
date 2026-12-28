"use strict";

const modeNames = {
  time: "Time-based",
  operations: "Operation-based",
  hybrid: "Hybrid",
  sweep: "Throughput sweep",
  coverage: "Full Dataset Coverage",
  size_sweep: "Automatic Dataset Size Sweep",
};
const costNames = {
  coverage_pct: "Dataset coverage (%)",
  unique_records: "Unique records accessed",
  verified_records: "Verified operations",
  dataset_ram_ratio: "Dataset-to-RAM ratio",
  storage_ram_ratio: "Live SSTables / cluster RAM",
  wall_s: "Phase wall time (s)",
  errors: "Failed calls",
  operations: "Completed operations",
  duration_s: "Measurement (s)",
  successful_operations: "Successful operations",
  successful_ops_s: "Successful ops/s",
  error_pct: "Error rate (%)",
  cpu_s_per_million: "CPU cost (CPU-s / 1M successful ops)",
  bytes_per_op: "Network bytes / successful op",
  disk_bytes_per_op: "Disk bytes / successful op",
  disk_read_bytes_per_op: "Disk read bytes / successful op",
  disk_write_bytes_per_op: "Disk write bytes / successful op",
  ops_per_core: "Ops/s per logical CPU",
  target_pct: "Target achieved (%)",
  steady_state_s: "Time to steady state (s)",
  client_saturation_pct: "Client saturation (%)",
  node_imbalance_pct: "Node imbalance · CPU (%)",
  node_imbalance_network_pct: "Node imbalance · network (%)",
  node_imbalance_disk_pct: "Node imbalance · disk I/O (%)",
  node_imbalance_storage_pct: "Node imbalance · stored data (%)",
};
function executionData() {
  const execution_mode = document.querySelector('input[name="execution"]:checked').value;
  const data = { execution_mode, repetitions: Number($("repetitions").value) };
  if (["operations", "hybrid"].includes(execution_mode))
    data.operation_count = Number($("operationCount").value);
  if (execution_mode === "sweep")
    data.sweep_rates = $("sweepRates")
      .value.split(",")
      .filter((n) => n.trim())
      .map(Number);
  if (execution_mode === "size_sweep") {
    data.dataset_sizes = $("datasetSizes")
      .value.split(",")
      .map((n) => Number(n.trim()));
    data.size_protocol = $("sizeProtocol").value;
  }
  if (execution_mode === "coverage" || data.size_protocol === "coverage") {
    data.access_order = $("accessOrder").value;
    data.dataset_passes = Number($("datasetPasses").value);
    data.coverage_seed = Number($("coverageSeed").value);
  }
  return data;
}
function executionControls() {
  const { execution_mode: mode, repetitions, operation_count, sweep_rates } = executionData();
  const { dataset_passes, dataset_sizes } = executionData(),
    full = dataset_passes != null;
  $("sizeSettings").hidden = !dataset_sizes;
  $("coverageSettings").hidden = $("coverageNote").hidden = !full;
  $("coverageSeed").disabled = $("accessOrder").value === "sequential";
  $("gb").parentElement.hidden = !!dataset_sizes;
  $("warmup").parentElement.hidden = full;
  const w = $("workload"),
    dist = $("distribution");
  if (full && !w.disabled) {
    w.dataset.restore = w.value;
    dist.dataset.restore = dist.value;
    w.value = "C";
    dist.value = "uniform";
    workloadInfo();
  } else if (!full && w.disabled && w.dataset.restore) {
    w.value = w.dataset.restore;
    dist.value = dist.dataset.restore;
    workloadInfo();
  }
  w.disabled = dist.disabled = full;
  dist.parentElement.hidden = full;
  const counted = operation_count != null;
  $("opsField").hidden = !counted;
  $("ratesField").hidden = !sweep_rates;
  $("target").parentElement.hidden = !!sweep_rates;
  $("before").parentElement.hidden = mode === "operations" || full;
  $("before").parentElement.firstChild.textContent =
    mode === "hybrid" ? "Time limit (s)" : mode === "sweep" ? "Duration per target (s)" : windowLabel();
  const runs = repetitions * (dataset_sizes?.length || sweep_rates?.length || 1);
  const gb = (dataset_sizes || [Number($("gb").value)]).reduce((a, b) => a + b, 0) * repetitions;
  const amount =
    fmt(gb, 0) +
    " GB of logical inserts" +
    (full ? " · " + fmt(gb * dataset_passes * 1000000, 0) + " measured reads" : "") +
    ". ";
  const info = {
    coverage: amount + "Verify all keys on every pass.",
    size_sweep:
      amount + "Sizes run in ascending order. Allow space for replicas, snapshots and compaction.",
    time: "Measure for the configured duration.",
    operations: "Finish the requested number of operations. Warmup runs separately.",
    hybrid: "Stop at the operation count or time limit, whichever comes first. Warmup runs separately.",
    sweep:
      "Enter 0 to run at the maximum rate, or a list such as 5000, 10000, 0 to compare limits. Targets run in ascending order and the maximum runs last.",
  }[mode];
  $("executionDetail").textContent =
    info +
    " " +
    fmt(runs, 0) +
    " fresh load" +
    (runs === 1 ? "" : "s") +
    (runs > 1 ? " · Automatic threads are calibrated once and reused across the series." : "");
  $("limitInfo").textContent = full
    ? "Coverage is verified after each pass. Additional passes restart the YCSB client and reuse the loaded data."
    : counted
      ? "Only measured operations count toward the limit. The YCSB process may take additional time to shut down."
      : "Each timed phase ends at the first YCSB report covering the requested duration.";
}
function windowLabel() {
  return mode === "ip" ? "Measurement duration (s)" : "Baseline duration (s)";
}
function executionSummary(plan, t, cold) {
  const limits = [];
  if (t.operation_count) limits.push(fmt(t.operation_count, 0) + " operations");
  if (plan.dataset_passes)
    limits.push(
      plan.dataset_passes + " pass(es), " + plan.access_order + " order, seed " + plan.coverage_seed,
    );
  else if (plan.mode !== "operations") limits.push(t.before + " s");
  let info =
    modeNames[plan.mode] +
    " · " +
    limits.join(" or ") +
    " per run · " +
    plan.repetitions +
    " repetition(s) per setting.\n" +
    "Target ops/s · " +
    plan.targets.map((n) => n || "Maximum").join(", ");
  if (plan.dataset_sizes)
    info +=
      "\nDataset sizes (GB) · " +
      plan.dataset_sizes.join(", ") +
      "\nTotal logical inserts · " +
      fmt(plan.dataset_sizes.reduce((a, b) => a + b, 0) * plan.repetitions, 0) +
      " GB. Check free disk space and snapshots.";
  if (plan.runs > 1)
    info +=
      "\n" +
      plan.runs +
      " fresh loads. Each new run removes the previous run's benchmark data. Thread counts stay fixed." +
      (cold ? " Cassandra restarts on every listed host for each run." : "");
  return info;
}
// Overall position. A series counts its finished runs as well as the current one.
function seriesPercent() {
  const b = job.batch,
    current = job.progress?.percent;
  if (!b) return current ?? null;
  return (100 * (b.index - 1 + (job.status === "done" ? 1 : (current || 0) / 100))) / b.total;
}
function batchProgress() {
  const b = job.batch,
    el = $("seriesProgress");
  el.hidden = !b;
  if (!b) return;
  const pct = seriesPercent();
  el.innerHTML =
    '<div class="section-title"><h2>Series · ' +
    b.index +
    " / " +
    b.total +
    "</h2><strong>" +
    fmt(pct, 1) +
    '%</strong></div><progress aria-label="Series progress" max="100" value="' +
    pct +
    '"></progress><p>Target · ' +
    (b.gb ? fmt(b.gb, 0) + " GB · " : "") +
    (b.target ? fmt(b.target, 0) + " ops/s" : "Maximum") +
    " · Repetition " +
    b.repetition +
    " · Series elapsed " +
    durationText(b.elapsed_s) +
    "</p>";
}
function runResearch(m) {
  const t = m.test || {},
    p = m.result?.phases?.before,
    b = m.batch;
  let html =
    "<h3>" +
    esc(modeNames[t.execution_mode] || "Time-based") +
    (b ? " · Run " + b.index + "/" + b.total + " · Repetition " + b.repetition : "") +
    "</h3>";
  html +=
    "<p>" +
    (t.target ? fmt(t.target, 0) + " target ops/s" : "Maximum rate") +
    (t.operation_count ? " · " + fmt(t.operation_count, 0) + " operation limit" : "") +
    (p?.stop_reason ? " · Stopped by " + esc(p.stop_reason) + " limit" : "") +
    "</p>";
  if (t.dataset_passes)
    html +=
      "<p>" +
      fmt(t.dataset_passes, 0) +
      " pass(es) · " +
      esc(t.access_order) +
      " order · Seed " +
      fmt(t.coverage_seed, 0) +
      "</p>";
  for (const [node, msg] of Object.entries(m.result?.load_warnings || {}))
    html += '<p class="warn">Load · ' + esc(node) + " · " + esc(msg) + "</p>";
  for (const msg of m.result?.instrumentation_notes || []) html += '<p class="mut">' + esc(msg) + "</p>";
  return html;
}

// Both historical traces and rate sweeps use numeric axes. Missing readings break the line.
function lineFigure(title, series, xLabel, fixed = 0, xmin = 0) {
  const valid = series.filter((s) => s.values.some((pair) => Number.isFinite(pair[1])));
  if (!valid.length) return "";
  let xmax = 0,
    ymax = fixed;
  for (const s of valid)
    for (const [x, y] of s.values) {
      xmax = Math.max(xmax, x);
      if (Number.isFinite(y)) ymax = Math.max(ymax, y);
    }
  xmax = xmax || 1;
  ymax = fixed && ymax <= fixed ? fixed : axisTop(ymax);
  if (xmin >= xmax) xmin = 0;
  const x = (v) => 73 + ((v - xmin) / (xmax - xmin)) * 438,
    y = (v) => 172 - (v / ymax) * 150;
  let svg =
    '<svg viewBox="0 0 540 218" role="img" aria-label="' +
    esc(title) +
    '"' +
    registerFigure({ width: 540, left: 73, right: 511, min: xmin, max: xmax, series: valid, xLabel }) +
    ">";
  for (const v of ticks(0, ymax))
    svg +=
      '<path d="M73 ' +
      y(v) +
      ' H511" stroke="var(--line)"/><text x="66" y="' +
      (y(v) + 4) +
      '" text-anchor="end">' +
      fmt(v) +
      "</text>";
  for (const v of ticks(xmin, xmax))
    svg += '<text x="' + x(v) + '" y="191" text-anchor="middle">' + fmt(v) + "</text>";
  svg += '<text x="292" y="212" text-anchor="middle">' + esc(xLabel) + "</text>";
  for (const s of valid) {
    let d = "",
      dots = "",
      pen = false;
    for (const [a, b] of s.values) {
      if (!Number.isFinite(b)) {
        pen = false;
        continue;
      }
      d += (pen ? "L" : "M") + x(a).toFixed(2) + " " + y(b).toFixed(2) + " ";
      pen = true;
      // Dots mark real settings in a sweep. Dense timelines read better as lines with a tooltip.
      if (s.values.length < 14)
        dots += '<circle cx="' + x(a) + '" cy="' + y(b) + '" r="4" fill="' + s.color + '"/>';
    }
    svg +=
      '<path fill="none" stroke="' +
      s.color +
      '" stroke-width="2" stroke-linejoin="round" d="' +
      d +
      '"/>' +
      dots;
  }
  const key = legend(valid);
  return (
    '<div class="lineFigure"><h3>' +
    esc(title) +
    '</h3><div class="traceKey">' +
    key +
    "</div>" +
    svg +
    "</svg></div>"
  );
}
const trendCache = new Map();
async function trendData(id, phase) {
  const path =
    "/api/runs/" + encodeURIComponent(id) + "/trends?phase=" + encodeURIComponent(phase) + "&detail=all";
  if (id === job.run_id) trendCache.delete(path);
  if (!trendCache.has(path)) {
    if (trendCache.size >= 24) trendCache.delete(trendCache.keys().next().value);
    trendCache.set(
      path,
      fetch(path)
        .then((r) => {
          if (!r.ok) throw Error("Could not read host samples.");
          return r.json();
        })
        .catch((e) => {
          trendCache.delete(path);
          throw e;
        }),
    );
  }
  return trendCache.get(path);
}
const hostNames = {
  heap_used_mib: "Heap used (MiB)",
  heap_committed_mib: "Committed heap (MiB)",
  heap_max_mib: "Maximum heap (MiB)",
  heap_initial_mib: "Initial heap (MiB)",
  heap_pct: "Heap used (%)",
  cpu_pct: "CPU (%)",
  ram_pct: "RAM (%)",
  ram_used_mib: "RAM used (MiB)",
  rx_mbps: "Network RX (Mbit/s)",
  tx_mbps: "Network TX (Mbit/s)",
  disk_read_mb_s: "Disk read (MB/s)",
  disk_write_mb_s: "Disk write (MB/s)",
  disk_iops: "Disk IOPS",
  disk_await_ms: "Disk latency · await (ms)",
  disk_util_pct: "Busiest disk (%)",
  storage_mib: "Live SSTables (MiB)",
  storage_ram_pct: "Live SSTables / RAM (%)",
  pending_compactions: "Pending compactions",
  compactions: "Completed compaction tasks",
  compacted_mib: "Compacted (MiB)",
  gc_count: "JVM collections",
  gc_ms: "JVM collection time (ms)",
};
const counters = ["gc_count", "gc_ms", "compactions", "compacted_mib"];
const heapKeys = ["heap_used_mib", "heap_committed_mib", "heap_max_mib", "heap_initial_mib", "heap_pct"];
const jmxKeys = [
  ...heapKeys,
  "gc_count",
  "gc_ms",
  "pending_compactions",
  "compactions",
  "compacted_mib",
  "storage_mib",
  "storage_ram_pct",
];
const jmxNote =
  "GC and completed work are changes per sampling interval. Pending tasks and live SSTables are point readings. Gaps indicate missing samples.";
const jmxMain = ["heap_pct", "gc_ms", "pending_compactions", "compacted_mib", "storage_mib"];
// Live charts are redrawn on every sample, so remember whether the extra readings are open.
let jmxExpanded = false;
document.addEventListener(
  "toggle",
  (e) => {
    if (e.target.matches?.("#jmxPlots .jmxMore")) jmxExpanded = e.target.open;
  },
  true,
);
function jmxFigures(sources, live = false) {
  let html = "",
    more = "";
  const firstTimes = sources.filter((s) => s.rows.length).map((s) => s.rows[0][0]);
  const start =
    live && firstTimes.length && sources.some((s) => s.rows.length >= job.jmx.limit)
      ? Math.min(...firstTimes)
      : 0;
  for (const key of jmxKeys) {
    const traces = sources.map(({ name, color, fields, rows }) => {
      const idx = fields.indexOf(key);
      const values = idx < 0 ? [] : rows.map((r) => [r[0], r[idx + 1]]);
      const current = values.at(-1)?.[1];
      return { color, values, name: live ? name + " · " + num(current) : name };
    });
    const title = hostNames[key] + (counters.includes(key) ? " per interval" : "");
    const plot = lineFigure(title, traces, "Seconds from phase start", 0, start);
    if (jmxMain.includes(key)) html += plot;
    else more += plot;
  }
  if (more)
    html +=
      '<details class="traceGroup jmxMore" ' +
      (jmxExpanded ? "open" : "") +
      '><summary>More JMX readings</summary><div class="lineGrid">' +
      more +
      "</div></details>";
  if (!html)
    return '<p class="mut jmxMissing">No JMX readings for this selection. Use Verify all metrics in Infrastructure to check local JMX access.</p>';
  const notes = sources.flatMap(({ name, fields, rows }) => {
    if (!rows.length) return [name + " · No samples"];
    const absent = jmxKeys.filter(
      (k) => fields.indexOf(k) < 0 || rows.every((row) => !Number.isFinite(row[fields.indexOf(k) + 1])),
    );
    if (absent.length === jmxKeys.length) return [name + " · JMX unavailable"];
    const gaps = jmxKeys.some(
      (k) => !absent.includes(k) && rows.some((row) => !Number.isFinite(row[fields.indexOf(k) + 1])),
    );
    return [
      absent.length && name + " · Missing " + absent.map((k) => hostNames[k]).join(", "),
      gaps && name + " · Incomplete JMX samples",
    ].filter(Boolean);
  });
  return (
    '<p class="mut jmxMissing">' +
    esc(jmxNote) +
    "</p>" +
    notes.map((n) => '<p class="warn jmxMissing">' + esc(n) + "</p>").join("") +
    html
  );
}
function renderLiveJmx() {
  const panel = $("liveJmx"),
    data = job.jmx,
    phase = $("jmxPhase"),
    node = $("jmxNode");
  panel.hidden = !data;
  if (!data) {
    panel.removeAttribute("data-run");
    $("jmxPlots").replaceChildren();
    $("liveDiagnosis").request = null;
    $("liveDiagnosis").replaceChildren();
    delete $("liveDiagnosis").dataset.signature;
    return;
  }
  const stages = ["load", "before", "transition", "after"].filter((k) => data.phases[k]);
  const names = Object.keys(job.hosts).sort();
  const caption = (name) => (name === job.hosts[name] ? name : name + " · " + job.hosts[name]);
  const options = JSON.stringify([stages, job.hosts]);
  const reset = panel.dataset.run !== job.run_id;
  if (reset || panel.dataset.menu !== options) {
    const prior = phase.value,
      host = node.value;
    panel.dataset.run = job.run_id;
    panel.dataset.menu = options;
    phase.innerHTML = option("", "Follow experiment") + stages.map((k) => option(k, label[k])).join("");
    node.innerHTML = option("", "All nodes") + names.map((k) => option(k, caption(k))).join("");
    if (!reset && stages.includes(prior)) phase.value = prior;
    if (names.includes(host)) node.value = host;
    phase.onchange = node.onchange = renderLiveJmx;
  }
  const active = phase.value || stages.at(-1);
  const rows = data.phases[active];
  const sources = names
    .map((name, i) => ({
      name: caption(name),
      id: name,
      color: chartColor(i),
      fields: data.fields,
      rows: rows[name] || [],
    }))
    .filter((s) => !node.value || s.id === node.value);
  const last = Math.max(0, ...sources.map((s) => s.rows.at(-1)?.[0] || 0));
  $("jmxStatus").textContent =
    label[active] + " · " + fmt(last, 1) + " s" + (busy && job.phase === active ? " · Live" : "");
  $("jmxCaption").textContent =
    "Latest " +
    data.limit +
    " samples per node in the selected phase. The legend shows each node’s last reading.";
  const stamp = JSON.stringify([
    job.run_id,
    active,
    sources.map((s) => [s.id, s.rows.length, s.rows.at(-1)]),
  ]);
  liveDiagnosis(active, stamp);
  if (reset || panel.dataset.stamp !== stamp) {
    panel.dataset.stamp = stamp;
    $("jmxPlots").innerHTML = jmxFigures(sources, true);
  }
}

const levels = { p95: "p95", p99: "p99", p999: "p99.9" };
function hostStat(key, peak = false) {
  if (counters.includes(key)) return key + "_total";
  if (["storage_mib", "storage_ram_pct"].includes(key) && !peak) return key + "_end";
  return key + (peak ? "_peak" : "_mean");
}
function metricNames() {
  const names = {
    ...costNames,
    ops_mean: "Throughput (ops/s)",
    elapsed_s: "Total execution time (s)",
    ram_total_mib_mean: "Host RAM (MiB)",
  };
  for (const [k, name] of Object.entries(hostNames)) {
    names[k + "_mean"] = name + " · mean";
    names[hostStat(k)] = name;
  }
  for (const op of opKeys)
    for (const [q, title] of Object.entries(levels)) {
      names[op + "_" + q + "_median_ms"] = operations[op] + " · median interval " + title + " (ms)";
      names[op + "_" + q + "_ms"] = operations[op] + " · overall " + title + " (ms)";
    }
  return names;
}
function chartGroup(title, body, expanded = false) {
  return !body
    ? ""
    : '<details class="traceGroup" ' +
        (expanded ? "open" : "") +
        "><summary>" +
        esc(title) +
        '</summary><div class="lineGrid">' +
        body +
        "</div></details>";
}
function choosePhase(el, phases, draw) {
  el.innerHTML =
    '<div class="phaseTabs">' +
    phases
      .map((k) => '<button type="button" data-phase="' + esc(k) + '">' + esc(label[k]) + "</button>")
      .join("") +
    '</div><div class="phaseContent"></div>';
  const buttons = el.querySelectorAll("button");
  for (const button of buttons)
    button.onclick = () => {
      for (const b of buttons) b.setAttribute("aria-pressed", b === button ? "true" : "false");
      draw(el.querySelector(".phaseContent"), button.dataset.phase);
    };
  if (buttons.length) buttons[0].click();
}
function runPanels(el, m) {
  const phases = ["before", "load", "transition", "after", "observe", "warmup", "startup"].filter(
    (k) => m.result?.phases?.[k] || m.result?.resources?.[k],
  );
  choosePhase(el, phases, (section, phase) => {
    const p = m.result?.phases?.[phase],
      group = m.result?.resources?.[phase] || {};
    let html = "";
    if (p) {
      html =
        '<div class="statStrip">' +
        Object.entries(costNames)
          .filter(([k]) => p[k] != null)
          .map(
            ([k, name]) => "<div><span>" + esc(name) + "</span><strong>" + num(p[k]) + "</strong></div>",
          )
          .join("") +
        "</div>";
      const rows = [];
      for (const op of opKeys)
        for (const [q, name] of Object.entries(levels)) {
          const key = op + "_" + q;
          if (p[key + "_ms"] != null || p[key + "_median_ms"] != null)
            rows.push([
              operations[op],
              name,
              num(p[key + "_ms"]),
              num(p[key + "_median_ms"]),
              num(p[key + "_worst_ms"]),
            ]);
        }
      if (rows.length)
        html += table(
          ["Operation", "Latency", "Overall (ms)", "Median interval (ms)", "Worst interval (ms)"],
          rows,
        );
      if (p.steady_note) html += '<p class="mut">' + esc(p.steady_note) + "</p>";
      if (p.error_note) html += '<p class="warn">' + esc(p.error_note) + "</p>";
      if (p.cpu_s_per_million == null || p.bytes_per_op == null)
        html +=
          '<p class="mut">Normalized costs require complete phase samples from all nodes and a verified successful operation count.</p>';
    }
    const metrics = [];
    for (const [node, row] of Object.entries(group)) {
      for (const [k, name] of Object.entries(hostNames)) {
        const stat = hostStat(k);
        if (row[stat] != null)
          metrics.push([
            node,
            name,
            stat.endsWith("_end") ? "End" : stat.endsWith("_total") ? "Total" : "Mean",
            num(row[stat]),
          ]);
      }
    }
    if (metrics.length)
      html +=
        '<details class="traceGroup"><summary>Resource measurements by node</summary>' +
        table(["Node", "Metric", "Statistic", "Value"], metrics) +
        "</details>";
    section.innerHTML = html + '<div class="tracePlots"></div>';
    renderTrends(section.querySelector(".tracePlots"), [m], phase, "");
  });
}
async function renderTrends(el, items, phase, host) {
  const token = Symbol();
  el.request = token;
  el.innerHTML = '<p class="mut">Reading saved samples…</p>';
  try {
    const data = await Promise.all(items.map((m) => trendData(m.id, phase)));
    if (el.request !== token) return;
    const ips = host ? [host] : [...new Set(data.flatMap((d) => Object.keys(d.hosts)))];
    const axis = "Seconds from phase start";
    const curves = (get, name) =>
      data.map((d, i) => ({
        name: items.length === 1 ? name : "R" + (i + 1),
        color: chartColor(i),
        values: get(d) || [],
      }));
    let html = "",
      latency = "";
    const ycsb = (title, key) =>
      lineFigure(
        title,
        curves((d) => d.workload[key], label[phase]),
        axis,
      );
    html += chartGroup(
      "Workload over time",
      ycsb("Throughput (ops/s)", "ops") + ycsb("Errors per interval", "errors"),
      true,
    );
    for (const op of opKeys)
      for (const [q, name] of Object.entries(levels))
        latency += ycsb(operations[op] + " " + name + " (ms)", op + "_" + q + "_ms");
    html += chartGroup("Latency by operation", latency);
    for (const ip of ips) {
      let main = "",
        extra = "";
      for (const [key, title] of Object.entries(hostNames)) {
        if (jmxKeys.includes(key)) continue;
        const plot = lineFigure(
          title + (counters.includes(key) ? " per interval" : ""),
          curves((d) => d.hosts[ip]?.map((row) => [row[0], row[1 + d.fields.indexOf(key)]]), ip),
          axis,
          ["cpu_pct", "ram_pct", "disk_util_pct"].includes(key) ? 100 : 0,
        );
        if (["cpu_pct", "ram_pct", "ram_used_mib"].includes(key)) main += plot;
        else extra += plot;
      }
      html += chartGroup(ip + " · CPU and RAM over time", main, true);
      if (
        items.some((m) => m.engine === "cassandra" && !m.kind) ||
        data.some((d) =>
          d.hosts[ip]?.some((r) =>
            jmxKeys.some((k) => d.fields.includes(k) && r[d.fields.indexOf(k) + 1] != null),
          ),
        )
      ) {
        html += chartGroup(
          ip + " · Cassandra JMX · " + label[phase],
          jmxFigures(
            data.map((d, i) => ({
              name: items.length === 1 ? ip : "R" + (i + 1),
              color: chartColor(i),
              fields: d.fields,
              rows: d.hosts[ip] || [],
            })),
          ),
          true,
        );
      }
      html += chartGroup(ip + " · Network and disk", extra);
    }
    if (!ips.length || !data.some((d) => Object.keys(d.hosts).length))
      html +=
        '<p class="mut">No host samples for this phase. Enable SSH monitoring before collection.</p>';
    el.innerHTML =
      html +
      '<p class="mut">Plots show up to 1,200 samples per series. Full samples are available in CSV and Excel.</p>';
    if (ips.length && items.some((m) => m.engine === "cassandra" && !m.kind))
      savedDiagnosis(el, items, phase, host);
  } catch (e) {
    if (el.request === token) el.textContent = e.message;
  }
}
function seriesGraphs(el, m, phase) {
  const study = m.study,
    bySize = study.axis === "gb",
    names = metricNames();
  const rows = [],
    hosts = new Set(),
    points = study.points.map((p) => {
      const max = !bySize && !p.target;
      return {
        // A run without a limit has no requested rate, so it is drawn at the rate it achieved.
        x: max ? p.metrics[""]?.ops_mean?.mean : p[study.axis],
        max,
        stats: phase === "load" ? p.load : p.metrics,
      };
    }),
    limited = points.filter((p) => !p.max);
  points.sort((a, b) => a.max - b.max);
  for (const point of points)
    for (const [ip, group] of Object.entries(point.stats)) {
      if (ip) hosts.add(ip);
      for (const [key, s] of Object.entries(group))
        rows.push([
          point.max ? "Maximum" : fmt(point.x, 0),
          ip || "Workload",
          names[key] || key,
          s.n,
          num(s.mean),
          num(s.sd),
          num(s.low),
          num(s.high),
        ]);
    }
  const axis = bySize ? "Dataset size (GB)" : "Target ops/s";
  const curve = (name, key, ip = "", i = 0, xKey = "") => ({
    name,
    color: chartColor(i),
    values: points
      .map((p) => [xKey ? p.stats[""]?.[xKey]?.mean : p.x, p.stats[ip]?.[key]?.mean])
      .filter((pair) => Number.isFinite(pair[0]))
      .sort((a, b) => a[0] - b[0]),
  });
  let html = "";
  if (bySize || (m.test.execution_mode === "sweep" && limited.length)) {
    let main = "",
      resources = "",
      extra = "",
      latency = "",
      ratios = "";
    const rate = [curve("Achieved", "ops_mean")];
    if (!bySize && phase !== "load")
      rate.push({ name: "Requested", color: "var(--mut)", values: limited.map((p) => [p.x, p.x]) });
    main += lineFigure("Throughput (ops/s)", rate, axis);
    for (const key of [
      "duration_s",
      "elapsed_s",
      "coverage_pct",
      "successful_ops_s",
      "error_pct",
      "cpu_s_per_million",
      "ops_per_core",
      "bytes_per_op",
      "disk_bytes_per_op",
      "steady_state_s",
      "client_saturation_pct",
      "node_imbalance_pct",
    ]) {
      const plot = lineFigure(names[key], [curve(label[phase], key)], axis);
      // A fixed duration says nothing in a rate sweep.
      if (key === "coverage_pct" || (key === "duration_s" && bySize)) main += plot;
      else extra += plot;
    }
    for (const [q, title] of Object.entries(levels)) {
      const plot = lineFigure(
        "Median interval " + title + " (ms)",
        opKeys.map((k, i) => curve(operations[k], k + "_" + q + "_median_ms", "", i)),
        axis,
      );
      if (q === "p99") main += plot;
      else latency += plot;
      latency += lineFigure(
        "Overall " + title + " (ms)",
        opKeys.map((k, i) => curve(operations[k], k + "_" + q + "_ms", "", i)),
        axis,
      );
    }
    for (const [k, title] of Object.entries(hostNames)) {
      const plot = lineFigure(
        title,
        [...hosts].map((ip, i) => curve(ip, hostStat(k), ip, i)),
        axis,
        ["cpu_pct", "ram_pct", "disk_util_pct"].includes(k) ? 100 : 0,
      );
      if (["cpu_pct", "ram_pct", "rx_mbps", "tx_mbps"].includes(k)) main += plot;
      else resources += plot;
    }
    if (bySize)
      for (const [key, title] of [
        ["dataset_ram_ratio", "Dataset-to-RAM ratio"],
        ["storage_ram_ratio", "Live SSTables / cluster RAM"],
      ]) {
        ratios += lineFigure("Throughput (ops/s)", [curve(label[phase], "ops_mean", "", 0, key)], title);
        ratios += lineFigure(
          "Median interval p99 (ms)",
          opKeys.map((op, i) => curve(operations[op], op + "_p99_median_ms", "", i, key)),
          title,
        );
      }
    html =
      (limited.length < points.length
        ? '<p class="mut">The maximum run is drawn at the rate it achieved. Its latency is measured from the actual start time, not the scheduled one, so do not compare it directly with the limited runs.</p>'
        : "") +
      '<div class="lineGrid">' +
      main +
      "</div>" +
      chartGroup("Latency percentiles", latency) +
      chartGroup("Disk, storage, compactions and JVM", resources) +
      chartGroup("Execution time and normalized costs", extra) +
      chartGroup("Dataset-to-memory ratio vs performance", ratios);
  }
  el.innerHTML =
    html +
    '<details class="traceGroup"><summary>Repetition statistics · 95% confidence intervals</summary><p>Each completed run contributes at most one observation per metric. Sample SD and two-sided Student t intervals require at least two observations.</p>' +
    table([axis, "Scope", "Metric", "N", "Mean", "Sample SD", "95% low", "95% high"], rows) +
    "</details>";
}
function renderStudies(items) {
  const groups = items.filter((m) => m.study);
  $("studies").innerHTML = groups
    .map((m, i) => {
      const study = m.study;
      return (
        '<section class="study"><div class="section-title"><h2>' +
        esc(modeNames[m.test.execution_mode]) +
        " · " +
        study.completed +
        " / " +
        study.total +
        ' complete</h2><button data-series="' +
        i +
        '">Select series</button></div><p>' +
        esc(mixDescription(m.test)) +
        " · " +
        esc(m.test.access_order || m.test.distribution) +
        " · " +
        esc(when(m.started)) +
        " · " +
        esc(study.id) +
        '</p><div class="studyPhases"></div></section>'
      );
    })
    .join("");
  $("studies")
    .querySelectorAll(".studyPhases")
    .forEach((el, i) => {
      const m = groups[i],
        phases = m.study.points.some((p) => Object.keys(p.load).length)
          ? ["before", "load"]
          : ["before"];
      choosePhase(el, phases, (target, k) => seriesGraphs(target, m, k));
    });
  $("studies")
    .querySelectorAll("[data-series]")
    .forEach(
      (button) =>
        (button.onclick = () => {
          selectOnly(groups[Number(button.dataset.series)].study.ids, items);
        }),
    );
}
