"use strict";

// Use one time axis with separate native-unit scales. No phase average is plotted as a sample.
function diagnosticStart(rows) {
  const first = rows[0].t;
  const step = rows.length > 1 ? rows[1].t - first : Math.max(1, first);
  return Math.min(first, Math.max(0, first - step));
}
function diagnosticPlot(node, op) {
  const rows = node.points,
    report = node.reports[op];
  const tracks = [
    ["ops", "Throughput", "ops/s", "var(--teal)"],
    [op + "_p99_ms", "p99", "ms", "var(--blue)"],
    ["gc_ms", "GC time", "ms", "var(--violet)"],
    ["pending_compactions", "Pending tasks", "tasks", "var(--warn)"],
    ["compactions", "Compactions", "tasks", "var(--teal)"],
    ["compacted_mib", "Compacted", "MiB", "var(--blue)"],
    ["heap_pct", "Heap used", "%", "var(--violet)"],
    ["cpu_pct", "Host CPU", "%", "var(--warn)"],
    ["disk_util_pct", "Busiest disk", "%", "var(--blue)"],
    ["link_pct", "Link usage", "%", "var(--teal)"],
  ].filter(([key]) => rows.some((r) => Number.isFinite(r[key])));
  if (!tracks.length) return '<p class="mut">No measured samples.</p>';
  const x0 = 166,
    width = 742,
    height = tracks.length * 64 + 62;
  const left = diagnosticStart(rows),
    right = Math.max(left + 0.001, rows.at(-1).t);
  const x = (t) => x0 + ((t - left) * width) / (right - left || 1);
  let svg =
    '<svg class="diagnosticPlot" tabindex="0" role="img" aria-label="Time-aligned throughput, latency and node counters. Use left and right arrows to inspect intervals." viewBox="0 0 930 ' +
    height +
    '">';
  for (let i = 0; i < 5; i++) {
    const t = left + (i * (right - left)) / 4;
    svg +=
      '<path stroke="var(--line)" d="M' +
      x(t) +
      " 22V" +
      (height - 40) +
      '"/><text x="' +
      x(t) +
      '" y="' +
      (height - 20) +
      '" text-anchor="middle">' +
      fmt(t, 1) +
      "</text>";
  }
  for (let i = 0; i < rows.length; i++) {
    const row = rows[i];
    if (
      !row.boundary &&
      row.overlap_pct != null &&
      row.ops != null &&
      (op === "throughput" || row[op + "_p99_ms"] != null) &&
      ((report.ops > 0 && row.ops <= 0.8 * report.ops) ||
        (report.p99 > 0 && row[op + "_p99_ms"] >= 1.5 * report.p99))
    ) {
      const start = i ? x((rows[i - 1].t + row.t) / 2) : x0;
      const end = i === rows.length - 1 ? x(right) : x((rows[i + 1].t + row.t) / 2);
      svg +=
        '<rect fill="var(--warn)" opacity=".12" x="' +
        start +
        '" y="22" width="' +
        (end - start) +
        '" height="' +
        (height - 62) +
        '"/>';
    }
  }
  for (const [i, [key, name, unit, color]] of tracks.entries()) {
    const top = 25 + 64 * i,
      bottom = top + 48,
      maximum = Math.max(key.endsWith("_pct") ? 100 : 0, ...rows.map((r) => r[key] || 0)) || 1;
    svg +=
      '<text x="5" y="' +
      (top + 16) +
      '" style="fill:' +
      color +
      '" font-weight="700">' +
      name +
      '</text><text x="5" y="' +
      (bottom - 6) +
      '" data-reading="' +
      key +
      '" data-unit="' +
      unit +
      '"></text>';
    svg +=
      '<text class="extent" x="158" y="' +
      (top + 7) +
      '" text-anchor="end">' +
      fmt(maximum, 2) +
      '</text><text class="extent" x="158" y="' +
      bottom +
      '" text-anchor="end">0</text><path d="M166 ' +
      bottom +
      'H908" stroke="var(--line)"/>';
    let path = "",
      pen = false;
    for (const row of rows) {
      const v = row[key];
      if (!Number.isFinite(v)) {
        pen = false;
        continue;
      }
      const point = x(row.t).toFixed(2) + " " + (bottom - (48 * v) / maximum).toFixed(2);
      path += (pen ? "L" : "M") + point + "l0.01 0 ";
      pen = true;
    }
    svg +=
      '<path fill="none" stroke="' +
      color +
      '" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" d="' +
      path +
      '"/>';
  }
  return (
    '<div class="scroll"><div class="diagnosticGraph">' +
    svg +
    '<path class="cursor" stroke="var(--ink)" stroke-dasharray="4 3" d="M0 22V' +
    (height - 40) +
    '"/><text x="538" y="' +
    (height - 3) +
    '" text-anchor="middle">Seconds from phase start</text></svg></div></div><p class="cursorInfo mut"></p>'
  );
}

function connectCursor(el, rows) {
  const svg = el.querySelector(".diagnosticPlot");
  if (!svg) return;
  let index = rows.length - 1;
  const left = diagnosticStart(rows),
    span = Math.max(0.001, rows.at(-1).t - left);
  function move(i) {
    index = Math.max(0, Math.min(rows.length - 1, i));
    const row = rows[index];
    svg
      .querySelector(".cursor")
      .setAttribute("transform", "translate(" + (166 + (742 * (row.t - left)) / span) + ",0)");
    svg.querySelectorAll("[data-reading]").forEach((t) => {
      const v = row[t.dataset.reading];
      t.textContent = v == null ? "—" : num(v) + " " + t.dataset.unit;
    });
    el.querySelector(".cursorInfo").textContent =
      fmt(row.t, 2) +
      " s · " +
      (row.overlap_pct == null ? "No matching node interval" : fmt(row.overlap_pct, 1) + "% overlap") +
      " · GC events " +
      fmt(row.gc_count, 0) +
      " · Heap " +
      fmt(row.heap_used_mib, 1) +
      " / " +
      fmt(row.heap_max_mib, 1) +
      " MiB · RAM " +
      fmt(row.ram_pct, 1) +
      "% · Disk " +
      fmt(row.disk_util_pct, 1) +
      "% · RX / TX " +
      fmt(row.rx_mbps, 1) +
      " / " +
      fmt(row.tx_mbps, 1) +
      " Mbit/s";
  }
  svg.onpointermove = svg.onpointerdown = (e) => {
    const bounds = svg.getBoundingClientRect();
    const t = left + ((((e.clientX - bounds.left) * 930) / bounds.width - 166) * span) / 742;
    let idx = 0;
    for (let i = 1; i < rows.length; i++)
      if (Math.abs(rows[i].t - t) < Math.abs(rows[idx].t - t)) idx = i;
    move(idx);
  };
  svg.onkeydown = (e) => {
    if (["ArrowLeft", "ArrowRight"].includes(e.key)) {
      e.preventDefault();
      move(index + (e.key === "ArrowLeft" ? -1 : 1));
    }
  };
  move(index);
}

function diagnosticHints(clues) {
  const hints = [];
  if (clues.some((c) => /GC|Heap/.test(c)))
    hints.push(
      "Check whether heap occupancy falls after collection. Compare repeated trials with one heap change at a time.",
    );
  if (clues.some((c) => /ompaction|Disk/.test(c)))
    hints.push(
      "Check disk await and whether the compaction queue keeps growing. Repeat after pending tasks drain.",
    );
  if (clues.includes("CPU pressure"))
    hints.push("Compare CPU usage across nodes and repeat at a lower target rate.");
  if (clues.includes("RAM pressure"))
    hints.push("Check memory available to the OS and the container limit before increasing heap.");
  if (clues.includes("Network pressure"))
    hints.push("Verify actual link capacity, retransmissions and competing traffic on this interface.");
  return hints.length ? "<ul>" + hints.map((h) => "<li>" + esc(h) + "</li>").join("") + "</ul>" : "";
}

function showDiagnostics(el, data, ip = "", live = false) {
  const hosts = Object.keys(data.nodes).filter((k) => !ip || ip === k);
  const prior = el.querySelector(".diagnosticNode")?.value;
  const priorOp = el.querySelector(".diagnosticOp")?.value;
  const expanded = el.querySelector(".signalEvidence")?.open;
  if (!hosts.length) {
    el.innerHTML =
      '<p class="mut">No paired workload and node data yet. A saved run needs series.csv and resources.csv.</p>';
    return;
  }
  const ops = data.operations.length ? data.operations : ["throughput"];
  el.innerHTML =
    '<div class="actions"><label>Node<select class="diagnosticNode">' +
    hosts.map((k) => option(k, k === data.nodes[k].name ? k : data.nodes[k].name + " · " + k)).join("") +
    '</select></label><label>p99 operation<select class="diagnosticOp">' +
    ops.map((k) => option(k, operations[k] || "Throughput only")).join("") +
    '</select></label></div><div class="diagnosticBody"></div>';
  const selector = el.querySelector(".diagnosticNode"),
    operation = el.querySelector(".diagnosticOp");
  if (hosts.includes(prior)) selector.value = prior;
  if (ops.includes(priorOp)) operation.value = priorOp;
  function draw() {
    const op = operation.value,
      node = data.nodes[selector.value],
      report = node.reports[op],
      body = el.querySelector(".diagnosticBody");
    const clues = report.signals.filter((s) => s.candidate).map((s) => s.name);
    const assessment = hosts.map((k) => {
      const r = data.nodes[k].reports[op];
      return [
        k,
        r.paired + " / " + r.intervals,
        r.slow,
        r.signals
          .filter((s) => s.candidate)
          .map((s) => s.name)
          .join(", ") || r.status,
      ];
    });
    const evidence = report.signals.map((s) => [
      s.name,
      s.rule,
      s.hits + " / " + s.slow,
      s.other + " / " + s.reference,
      s.difference == null ? "—" : fmt(s.difference, 1) + " pp",
      s.candidate ? "Candidate" : "—",
    ]);
    body.innerHTML =
      '<p class="mut">Throughput and p99 cover the whole workload. Other tracks show ' +
      esc(selector.value) +
      ". GC time and compaction work are per interval. Shading marks slow intervals. Hover, tap or use arrow keys to inspect aligned readings.</p>" +
      '<div class="diagnosticSplit"><div>' +
      diagnosticPlot(node, op) +
      "</div><div>" +
      '<h3>Automatic bottleneck analysis</h3><p class="' +
      (clues.length ? "warn" : "mut") +
      '">' +
      esc(report.status + (clues.length ? " · " + clues.join(", ") : "")) +
      "</p>" +
      '<p class="mut">' +
      (live ? "Latest window" : "Full phase") +
      " · Median " +
      fmt(report.ops, 1) +
      " ops/s" +
      (report.p99 != null ? " · Median interval p99 " + fmt(report.p99, 3) + " ms" : "") +
      " · " +
      report.slow +
      " slow intervals out of " +
      report.paired +
      " pairs. These associations need confirmation in controlled trials.</p>" +
      diagnosticHints(clues) +
      table(["Node", "Paired / eligible", "Slow", "Possible bottlenecks"], assessment) +
      '<details class="signalEvidence" ' +
      (expanded ? "open" : "") +
      "><summary>Evidence and thresholds · " +
      esc(selector.value) +
      "</summary><p>Slow means throughput at least 20% below its median or the selected p99 at least 50% above its median. A candidate needs eight measured pairs, at least two slow and three reference intervals, and at least two hits covering half of the slow intervals. The hit rate must be at least 30 percentage points higher during slow intervals.</p>" +
      (evidence.length
        ? table(["Signal", "Threshold", "Slow hits", "Reference hits", "Difference", "Flag"], evidence)
        : "<p>Insufficient node counters.</p>") +
      '<p class="mut">Only intervals overlapping by more than half of both durations are paired. GC time measures collection time. Completed compactions can include other tables. Confirm suspected limits with controlled repeat trials. Network checks require an interface speed in the inventory. GC and compaction counters cover the whole node JVM.</p></details></div></div>';
    connectCursor(body, node.points);
  }
  selector.onchange = operation.onchange = draw;
  draw();
}

async function fetchDiagnosis(el, url, ip, live) {
  const token = Symbol();
  el.request = token;
  try {
    const res = await fetch(url, { cache: "no-store" });
    if (!res.ok) throw Error("Could not read the aligned intervals.");
    const data = await res.json();
    if (el.request === token) showDiagnostics(el, data, ip, live);
  } catch (e) {
    if (el.request === token) {
      el.textContent = e.message;
      delete el.dataset.signature;
    }
  }
}

function liveDiagnosis(active, stamp) {
  const el = $("liveDiagnosis");
  const ip = job.hosts[$("jmxNode").value] || "";
  const signature = JSON.stringify([
    stamp,
    job.series.at(-1)?.phase === active ? job.series.at(-1).elapsed_s : null,
    job.status,
    ip,
  ]);
  if (el.dataset.signature === signature) return;
  el.dataset.signature = signature;
  const query = new URLSearchParams({ engine, mode, phase: active, run: job.run_id });
  fetchDiagnosis(el, "/api/job/diagnostics?" + query, ip, true);
}

function savedDiagnosis(el, items, phase, ip) {
  if (!["load", "before", "after", "transition"].includes(phase)) return;
  const view = document.createElement("section");
  view.className = "diagnosticPanel";
  view.innerHTML =
    "<h3>Performance and node activity · " +
    esc(label[phase]) +
    "</h3>" +
    (items.length > 1
      ? "<label>Experiment<select>" +
        items.map((m, i) => option(i, "R" + (i + 1) + " · " + m.id)).join("") +
        "</select></label>"
      : "") +
    '<div class="diagnoses"></div>';
  el.prepend(view);
  const select = view.querySelector("select"),
    output = view.querySelector(".diagnoses");
  function load() {
    const m = items[Number(select?.value || 0)];
    output.textContent = "Aligning samples…";
    fetchDiagnosis(
      output,
      "/api/runs/" + encodeURIComponent(m.id) + "/diagnostics?phase=" + encodeURIComponent(phase),
      ip,
      false,
    );
  }
  if (select) select.onchange = load;
  load();
}
