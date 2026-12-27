"use strict";

let selectedRuns = [];
const selectedIds = new Set();
const chartPalette = ["var(--teal)", "var(--blue)", "var(--warn)", "var(--violet)", "var(--red)"];

// A controller that stopped during a run leaves it marked as running. It can still be deleted.
const isLive = (m) => m.status === "running" && busy && m.id === job.run_id;

function runSelector(m) {
  if (isLive(m)) return "";
  return (
    '<label class="chooseRun"><input type="checkbox" class="runCheck" value="' +
    esc(m.id) +
    '" aria-label="Select ' +
    esc(m.id) +
    '" ' +
    (selectedIds.has(m.id) ? "checked" : "") +
    "></label>"
  );
}

function canCompare(m) {
  const r = m.result || {};
  if (m.status === "running") return false;
  return Object.keys(r.phases || {}).length > 0 || Object.keys(r.resources || {}).length > 0;
}

function setupResults(items) {
  const candidates = items.filter((m) => !isLive(m));
  const present = new Set(candidates.map((m) => m.id));
  for (const id of selectedIds) if (!present.has(id)) selectedIds.delete(id);
  function update() {
    selectedRuns = candidates.filter((m) => selectedIds.has(m.id));
    const n = selectedRuns.length,
      eligible = selectedRuns.every(canCompare);
    $("selectionCount").textContent = n
      ? n + " selected" + (eligible ? "" : " · Runs without phase data cannot be compared.")
      : "No runs selected";
    $("clearRuns").disabled = !n;
    $("exportRuns").disabled = !n || selectedRuns.some((m) => m.status === "running");
    $("deleteRuns").disabled = !n || busy;
    $("compareRuns").disabled = n < 2 || !eligible;
    if ($("compareRuns").disabled) $("comparison").hidden = true;
    if (!$("comparison").hidden) fillFilters();
  }
  $("runs").onchange = (e) => {
    if (!e.target.matches(".runCheck")) return;
    if (e.target.checked) selectedIds.add(e.target.value);
    else selectedIds.delete(e.target.value);
    update();
  };
  $("clearRuns").onclick = () => {
    selectedIds.clear();
    document.querySelectorAll(".runCheck").forEach((box) => (box.checked = false));
    update();
  };
  $("compareRuns").onclick = () => {
    $("comparison").hidden = false;
    fillFilters();
    $("comparePanel").scrollIntoView({ block: "start" });
  };
  for (const key of ["comparePhase", "compareNode", "compareStat"]) $(key).onchange = drawComparison;
  $("exportRuns").onclick = exportResults;
  $("deleteRuns").onclick = deleteResults;
  update();
}

async function deleteResults() {
  const ids = selectedRuns.map((m) => m.id);
  const names = selectedRuns
    .slice(0, 8)
    .map(
      (m) =>
        (m.started ? when(m.started) + " · " : "") + (m.test?.workload ? workloadName(m.test) : m.id),
    );
  if (ids.length > 8) names.push("and " + (ids.length - 8) + " more");
  if (
    !confirm(
      "Permanently delete " +
        (ids.length === 1 ? "this result" : "these " + ids.length + " results") +
        " with all logs and CSV files?\n\n" +
        names.join("\n") +
        "\n\nData on the database nodes is not removed. This cannot be undone.",
    )
  )
    return;
  $("deleteRuns").disabled = true;
  try {
    await api("runs/delete", { ids, confirm: ids });
    ids.forEach((id) => selectedIds.delete(id));
    message(ids.length === 1 ? "Result deleted." : ids.length + " results deleted.", false);
  } catch (e) {
    message(e.message);
  }
  await runs();
}

async function exportResults() {
  const button = $("exportRuns");
  button.disabled = true;
  button.textContent = "Preparing workbook…";
  try {
    const res = await fetch("/api/runs/export", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        ids: selectedRuns.map((m) => m.id),
        ...($("comparison").hidden
          ? {}
          : {
              phase: $("comparePhase").value,
              node: $("compareNode").value,
              stat: $("compareStat").value,
            }),
      }),
    });
    if (!res.ok)
      throw Error((await res.json().catch(() => ({}))).error || "Could not export these runs.");
    const url = URL.createObjectURL(await res.blob());
    const link = document.createElement("a");
    link.href = url;
    link.download = "DBMetron-results.xlsx";
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  } catch (e) {
    message(e.message);
  } finally {
    button.disabled = !selectedRuns.length;
    button.textContent = "Export Excel";
  }
}

// Match hosts by IP, even when managed node names or list positions differ.
function nodeMap(m) {
  const nodes = new Map();
  for (const n of [...(m.nodes || []), m.peer]) {
    if (n?.name) nodes.set(n.ip || n.name, n.name);
  }
  for (const group of Object.values(m.result?.resources || {})) {
    for (const name of Object.keys(group)) {
      if (![...nodes.values()].includes(name)) nodes.set(name, name);
    }
  }
  return nodes;
}
function fillFilters() {
  const phase = $("comparePhase"),
    node = $("compareNode");
  const oldPhase = phase.value,
    oldNode = node.value;
  const phases = ["before", "load", "transition", "after", "observe", "warmup", "startup"].filter((k) =>
    selectedRuns.some((m) => m.result?.phases?.[k] || m.result?.resources?.[k]),
  );
  phase.innerHTML = phases.map((k) => option(k, label[k])).join("");
  if (phases.includes(oldPhase)) phase.value = oldPhase;
  const hosts = new Set(selectedRuns.flatMap((m) => [...nodeMap(m).keys()]));
  node.innerHTML = option("", "All nodes") + [...hosts].map((k) => option(k)).join("");
  if (hosts.has(oldNode)) node.value = oldNode;
  drawComparison();
}
function chartColor(i) {
  if (i < chartPalette.length) return chartPalette[i];
  return "hsl(" + ((i * 137.508) % 360).toFixed(2) + "deg 68% var(--trace-lightness))";
}
function runBadge(i) {
  return '<b class="runBadge" style="--run-color:' + chartColor(i) + '">R' + (i + 1) + "</b>";
}
// Differences use the first selected run as the reference.
function change(v, base, i) {
  if (!i) return Number.isFinite(base) ? "base" : "";
  if (!Number.isFinite(v) || !(base > 0)) return "";
  const pct = (100 * (v - base)) / base;
  return (pct > 0 ? "+" : pct < 0 ? "−" : "") + fmt(Math.abs(pct), Math.abs(pct) < 10 ? 1 : 0) + "%";
}
function bars(title, values, ceiling = 0) {
  const max = Math.max(ceiling, ...values.filter(Number.isFinite), 0);
  return (
    '<div class="barGroup"><h3>' +
    esc(title) +
    "</h3>" +
    values
      .map((v, i) => {
        const has = Number.isFinite(v);
        const color = chartColor(i);
        const width = has && max > 0 ? Math.min(100, (v / max) * 100) : 0;
        return (
          '<div class="barLine">' +
          runBadge(i) +
          '<div class="barTrack"><div style="background:' +
          color +
          ";width:" +
          width +
          '%"></div></div><strong>' +
          (has ? num(v) : "—") +
          "</strong>" +
          (values.length > 1 ? "<em>" + change(v, values[0], i) + "</em>" : "") +
          "</div>"
        );
      })
      .join("") +
    "</div>"
  );
}
function drawComparison() {
  const phase = $("comparePhase").value,
    peak = $("compareStat").value === "peak";
  const perf = selectedRuns.map((m) => m.result?.phases?.[phase]);
  let html =
    '<div class="runKey">' +
    selectedRuns
      .map((m, i) => {
        const t = m.test || {};
        const details = [
          t.workload ? mixDescription(t) + " · " + (t.access_order || t.distribution) : m.kind,
          t.gb ? t.gb + " GB" : "",
          t.threads ? (phase === "load" ? t.load_threads : t.threads) + " threads" : "",
          phase === "load" ? "Insert · observed" : m.measurement?.latency,
          t.workload && phase !== "load"
            ? Number(t.target)
              ? t.target + " target ops/s"
              : "Uncapped"
            : "",
          t.note,
          m.complete ? "" : "Incomplete",
          m.measurement?.host_monitoring === false ? "No SSH metrics" : "",
          Object.keys(m.result?.monitor_warnings || {}).length ? "Partial metrics" : "",
        ]
          .filter(Boolean)
          .join(" · ");
        return (
          "<div>" +
          runBadge(i) +
          "<span><strong>" +
          esc(m.started ? when(m.started) : m.id) +
          "</strong> · " +
          esc(details) +
          "</span></div>"
        );
      })
      .join("") +
    "</div>";
  if (
    phase !== "load" &&
    new Set(selectedRuns.map((m) => m.measurement?.latency).filter(Boolean)).size > 1
  )
    html += '<p class="warn">These runs mix intended and observed latency. Compare p99 with care.</p>';
  if (perf.some(Boolean)) {
    html +=
      '<h3 class="groupTitle">YCSB · entire workload</h3><div class="barGrid">' +
      bars(
        "Mean throughput · ops/s",
        perf.map((p) => p?.ops_mean),
      );
    for (const op of opKeys)
      for (const [q, title] of Object.entries(levels)) {
        for (const [suffix, stat] of [
          [peak ? "_worst_ms" : "_median_ms", peak ? "worst interval" : "median interval"],
          ["_ms", "overall"],
        ]) {
          const values = perf.map((p) => p?.[op + "_" + q + suffix]);
          if (values.some(Number.isFinite))
            html += bars(operations[op] + " " + title + " · " + stat + " · ms", values);
        }
      }
    html += "</div>";
    if (perf.some((p) => p?.errors))
      html += '<p class="warn">At least one run reported errors. Review its phase summary.</p>';
  }
  if (perf.some((p) => p?.operations != null)) {
    html += '<h3 class="groupTitle">Execution and efficiency</h3><div class="barGrid">';
    for (const [key, title] of Object.entries({ ...costNames, elapsed_s: "Total execution time (s)" })) {
      const values = selectedRuns.map((m, i) => (key === "elapsed_s" ? m.elapsed_s : perf[i]?.[key]));
      if (values.some(Number.isFinite)) html += bars(title, values);
    }
    html += "</div>";
  }
  renderTrends($("comparisonTrends"), selectedRuns, phase, $("compareNode").value);
  const maps = selectedRuns.map(nodeMap);
  const hosts = $("compareNode").value
    ? [$("compareNode").value]
    : [...new Set(maps.flatMap((m) => [...m.keys()]))];
  const groups = hosts.map((ip) => ({
    ip,
    samples: selectedRuns.map((m, i) => m.result?.resources?.[phase]?.[maps[i].get(ip)]),
  }));
  const columns = Object.entries(hostNames).filter(([k]) =>
    groups.some((g) => g.samples.some((r) => r?.[hostStat(k, peak)] != null)),
  );

  html +=
    '<h3 class="groupTitle">Resources by node · ' + (peak ? "peak" : "time-weighted mean") + "</h3>";
  if (!groups.some((g) => g.samples.some(Boolean)))
    html +=
      "<p>No host samples for this selection. Enable SSH monitoring before running an experiment to collect node metrics.</p>";
  else {
    const scales = columns.map(([key]) =>
      ["cpu_pct", "ram_pct", "disk_util_pct"].includes(key)
        ? 100
        : Math.max(0, ...groups.flatMap((g) => g.samples.map((s) => s?.[hostStat(key, peak)] ?? 0))),
    );
    for (const { ip, samples } of groups) {
      const names = [...new Set(maps.map((m) => m.get(ip)).filter((n) => n && n !== ip))];
      html += '<div class="nodeGroup"><strong>' + esc([ip, ...names].join(" · ")) + "</strong>";
      if (samples.some(Boolean)) {
        html +=
          '<div class="barGrid">' +
          columns
            .map(([key, title], idx) =>
              bars(
                title + (jmxKeys.includes(key) ? " · " + hostStat(key, peak).split("_").at(-1) : ""),
                samples.map((s) => s?.[hostStat(key, peak)]),
                scales[idx],
              ),
            )
            .join("") +
          "</div>";
      } else html += "<p>No samples for this phase.</p>";
      html += "</div>";
    }
  }
  $("comparisonBody").innerHTML =
    html +
    '<p class="mut">Percentages show the difference from R1. A dash means no measurement. Each chart starts at zero. CPU, RAM and disk utilization use a 0–100 scale. GC and compaction counters are totals. Storage uses the final or peak reading. RX and TX include all traffic on the monitored interface.</p>';
}
