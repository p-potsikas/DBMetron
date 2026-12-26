"use strict";

const modeNames = {
  time: "Time-based",
  operations: "Operation-based",
  hybrid: "Hybrid",
  sweep: "Throughput sweep",
};
const costNames = {
  operations: "Completed operations",
  duration_s: "Measurement (s)",
  successful_operations: "Successful operations",
  successful_ops_s: "Successful ops/s",
  error_pct: "Error rate (%)",
  cpu_s_per_million: "CPU-s / 1M successful ops",
  bytes_per_op: "Network bytes / successful op",
  ops_per_core: "Ops/s per logical CPU",
  target_pct: "Target achieved (%)",
};
function executionData() {
  const execution_mode = document.querySelector('input[name="execution"]:checked').value;
  const data = { execution_mode, repetitions: Number($("repetitions").value) };
  if (["operations", "hybrid"].includes(execution_mode))
    data.operation_count = Number($("operationCount").value);
  if (execution_mode === "sweep")
    data.sweep_rates = $("sweepRates")
      .value.split(",")
      .map((n) => Number(n.trim()));
  return data;
}
function executionControls() {
  const { execution_mode: mode, repetitions, operation_count, sweep_rates } = executionData();
  const counted = operation_count != null;
  $("opsField").hidden = !counted;
  $("ratesField").hidden = !sweep_rates;
  $("target").parentElement.hidden = !!sweep_rates;
  $("before").parentElement.hidden = mode === "operations";
  $("before").parentElement.firstChild.textContent =
    mode === "hybrid" ? "Time limit (s)" : mode === "sweep" ? "Duration per target (s)" : windowLabel();
  const runs = repetitions * (sweep_rates?.length || 1);
  const info = {
    time: "Measure for the configured duration.",
    operations: "Finish the requested number of operations. Warmup runs separately.",
    hybrid: "Stop at the operation count or time limit, whichever comes first. Warmup runs separately.",
    sweep:
      "Run every target in ascending order. The target replaces the single rate for each measurement.",
  }[mode];
  $("executionDetail").textContent =
    info +
    " " +
    fmt(runs, 0) +
    " fresh load" +
    (runs === 1 ? "" : "s") +
    (runs > 1 ? " · Automatic threads are calibrated once and reused across the series." : "");
  $("limitInfo").textContent = counted
    ? "Only measured operations count toward the limit. The YCSB process may take additional time to shut down."
    : "Each timed phase ends at the first YCSB report covering the requested duration.";
}
function windowLabel() {
  return mode === "ip" ? "Measurement duration (s)" : "Baseline duration (s)";
}
function executionSummary(plan, t, cold) {
  const limits = [];
  if (t.operation_count) limits.push(fmt(t.operation_count, 0) + " operations");
  if (plan.mode !== "operations") limits.push(t.before + " s");
  let info =
    modeNames[plan.mode] +
    " · " +
    limits.join(" or ") +
    " per run · " +
    plan.repetitions +
    " repetition(s) per target.\n" +
    "Target ops/s · " +
    plan.targets.map((n) => n || "Unlimited").join(", ");
  if (plan.runs > 1)
    info +=
      "\n" +
      plan.runs +
      " fresh loads. Each new run removes the previous run's benchmark data. Thread counts stay fixed." +
      (cold ? " Cassandra restarts on every listed host for each run." : "");
  return info;
}
function batchProgress() {
  const b = job.batch,
    el = $("seriesProgress");
  el.hidden = !b;
  if (!b) return;
  const complete = job.status === "done",
    pct = (100 * (b.index - 1 + (complete ? 1 : (job.progress?.percent || 0) / 100))) / b.total;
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
    (b.target ? fmt(b.target, 0) + " ops/s" : "Unlimited") +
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
    (t.target ? fmt(t.target, 0) + " target ops/s" : "Uncapped") +
    (t.operation_count ? " · " + fmt(t.operation_count, 0) + " operation limit" : "") +
    (p?.stop_reason ? " · Stopped by " + esc(p.stop_reason) + " limit" : "") +
    "</p>";
  if (p?.operations == null) return html;
  html +=
    '<div class="statStrip">' +
    Object.entries(costNames)
      .filter(([k]) => p[k] != null)
      .map(([k, name]) => "<div><span>" + name + "</span><strong>" + fmt(p[k], 4) + "</strong></div>")
      .join("") +
    "</div>";
  if (p.error_note) html += '<p class="warn">' + esc(p.error_note) + "</p>";
  if (p.cpu_s_per_million == null || p.bytes_per_op == null)
    html +=
      '<p class="mut">Normalized resource costs need complete phase samples from all hosts and a known successful operation count.</p>';
  return html;
}

// Both historical traces and rate sweeps use numeric axes. Missing readings break the line.
function lineFigure(title, series, xLabel, fixed = 0) {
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
  ymax = ymax || 1;
  const x = (v) => 73 + (v / xmax) * 438,
    y = (v) => 172 - (v / ymax) * 150;
  let svg = '<svg viewBox="0 0 540 218" role="img" aria-label="' + esc(title) + '">';
  for (const f of [0, 0.25, 0.5, 0.75, 1]) {
    const top = y(ymax * f);
    svg +=
      '<path d="M73 ' +
      top +
      ' H511" stroke="var(--line)"/><text x="66" y="' +
      (top + 4) +
      '" text-anchor="end">' +
      fmt(ymax * f, 2) +
      '</text><text x="' +
      x(xmax * f) +
      '" y="191" text-anchor="middle">' +
      fmt(xmax * f, 1) +
      "</text>";
  }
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
      if (s.values.length * valid.length <= 4000)
        dots +=
          '<circle cx="' +
          x(a) +
          '" cy="' +
          y(b) +
          '" r="' +
          (s.values.length < 60 ? 3 : 1.6) +
          '" fill="' +
          s.color +
          '"><title>' +
          esc(s.name) +
          " · " +
          fmt(a, 2) +
          " → " +
          fmt(b, 4) +
          "</title></circle>";
    }
    svg +=
      '<path fill="none" stroke="' +
      s.color +
      '" stroke-width="2.2" stroke-linejoin="round" d="' +
      d +
      '"/>' +
      dots;
  }
  const key = valid
    .map((s) => '<span style="color:' + s.color + '">● ' + esc(s.name) + "</span>")
    .join(" ");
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
  const path = "/api/runs/" + encodeURIComponent(id) + "/trends?phase=" + encodeURIComponent(phase);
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
async function renderTrends(el, items, phase, host) {
  const token = Symbol();
  el.request = token;
  el.innerHTML = '<p class="mut">Reading CPU and RAM samples…</p>';
  try {
    const data = await Promise.all(items.map((m) => trendData(m.id, phase)));
    if (el.request !== token) return;
    const ips = host ? [host] : [...new Set(data.flatMap((d) => Object.keys(d)))];
    let html = "";
    for (const ip of ips) {
      const series = (index) =>
        data.map((d, i) => ({
          name: items.length === 1 ? ip : "R" + (i + 1),
          color: chartColor(i),
          values: (d[ip] || []).map((row) => [row[0], row[index]]),
        }));
      const axis = phase ? "Seconds from phase start" : "Measurement timeline (s)";
      const charts =
        lineFigure("CPU utilization (%)", series(1), axis, 100) +
        lineFigure("RAM utilization (%)", series(2), axis, 100) +
        lineFigure("RAM used (MiB)", series(3), axis);
      if (charts)
        html +=
          '<h3 class="groupTitle">' +
          esc(ip) +
          ' · CPU and RAM over time</h3><div class="lineGrid">' +
          charts +
          "</div>";
    }
    el.innerHTML = html
      ? html +
        '<p class="mut">Up to 1,200 samples per host are displayed. Full readings are available in Excel and resources.csv.</p>'
      : '<p class="mut">No time series for this selection. Host charts require saved SSH samples.</p>';
  } catch (e) {
    if (el.request === token) el.textContent = e.message;
  }
}
function renderStudies(items) {
  const groups = items.filter((m) => m.study);
  $("studies").innerHTML = groups
    .map((m, i) => {
      const study = m.study;
      const names = {
        ...costNames,
        ops_mean: "Throughput (ops/s)",
        elapsed_s: "Total execution time (s)",
        cpu_pct_mean: "CPU (%)",
        ram_pct_mean: "RAM (%)",
        ram_used_mib_mean: "RAM (MiB)",
        rx_mbps_mean: "RX (Mbit/s)",
        tx_mbps_mean: "TX (Mbit/s)",
      };
      for (const op of opKeys) names[op + "_p99_median_ms"] = operations[op] + " p99 (ms)";
      const rows = [],
        hosts = new Set();
      for (const p of study.points)
        for (const [ip, group] of Object.entries(p.metrics)) {
          if (ip) hosts.add(ip);
          for (const [k, s] of Object.entries(group))
            rows.push([
              fmt(p.target, 0),
              ip || "Workload",
              names[k] || k,
              s.n,
              fmt(s.mean, 5),
              fmt(s.sd, 5),
              fmt(s.low, 5),
              fmt(s.high, 5),
            ]);
        }
      let charts = "";
      if (m.test.execution_mode === "sweep" && study.points.length) {
        const curve = (name, key, ip = "", i = 0) => ({
          name,
          color: chartColor(i),
          values: study.points.map((p) => [p.target, p.metrics[ip]?.[key]?.mean]),
        });
        const axis = "Target ops/s";
        charts += lineFigure(
          "Achieved vs requested ops/s",
          [
            curve("Achieved", "ops_mean"),
            {
              name: "Requested",
              color: "var(--mut)",
              values: study.points.map((p) => [p.target, p.target]),
            },
          ],
          axis,
        );
        charts += lineFigure(
          "Median interval p99 (ms)",
          opKeys.map((k, i) => curve(operations[k], k + "_p99_median_ms", "", i)),
          axis,
        );
        for (const k of ["cpu_pct_mean", "ram_pct_mean", "rx_mbps_mean", "tx_mbps_mean"])
          charts += lineFigure(
            names[k],
            [...hosts].map((ip, i) => curve(ip, k, ip, i)),
            axis,
            k.includes("pct") ? 100 : 0,
          );
      }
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
        esc(m.test.distribution) +
        " · " +
        esc(m.started) +
        " · " +
        esc(study.id) +
        '</p><div class="lineGrid">' +
        charts +
        "</div><details><summary>Repetition statistics · 95% confidence intervals</summary><p>Only completed baseline runs enter the estimates, grouped by target. SD and two-sided Student t intervals require at least two observations per metric.</p>" +
        table(
          ["Target ops/s", "Scope", "Metric", "N", "Mean", "Sample SD", "95% low", "95% high"],
          rows,
        ) +
        "</details></section>"
      );
    })
    .join("");
  $("studies")
    .querySelectorAll("[data-series]")
    .forEach(
      (button) =>
        (button.onclick = () => {
          const ids = new Set(groups[Number(button.dataset.series)].study.ids);
          selectedIds.clear();
          document.querySelectorAll(".runCheck").forEach((box) => {
            box.checked = ids.has(box.value);
            if (box.checked) selectedIds.add(box.value);
          });
          setupResults(items);
          $("comparePanel").scrollIntoView();
        }),
    );
}
