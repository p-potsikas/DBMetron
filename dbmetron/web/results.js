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

function deleteButton(m) {
  if (isLive(m)) return "";
  const name = "Delete the result of " + (m.started ? when(m.started) : m.id);
  return (
    '<button type="button" class="deleteRun" data-delete="' +
    esc(m.id) +
    '" title="Delete this result" aria-label="' +
    esc(name) +
    '"' +
    (busy ? " disabled" : "") +
    '><svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v5M14 11v5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg></button>'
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
    document.querySelectorAll(".deleteRun").forEach((button) => (button.disabled = busy));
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
  $("runs").onclick = (e) => {
    const button = e.target.closest("[data-delete]");
    if (button) deleteResults(items.filter((m) => m.id === button.dataset.delete));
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
  $("deleteRuns").onclick = () => deleteResults(selectedRuns);
  update();
}

async function deleteResults(chosen) {
  const ids = chosen.map((m) => m.id);
  const names = chosen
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
  document.querySelectorAll("#deleteRuns, .deleteRun").forEach((button) => (button.disabled = true));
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
              : "Maximum rate"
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

function selectOnly(list, items) {
  const ids = new Set(list);
  selectedIds.clear();
  document.querySelectorAll(".runCheck").forEach((box) => {
    box.checked = ids.has(box.value);
    if (box.checked) selectedIds.add(box.value);
  });
  setupResults(items);
  $("comparePanel").scrollIntoView();
}

// Runs with the same settings form one row. Each completed run is one observation.
function groupedHistory(items) {
  const groups = $("groupRuns").checked ? items.filter((m) => m.group).map((m) => m.group) : [];
  const byRun = new Map(groups.flatMap((g) => g.ids.map((id) => [id, g])));
  const seen = new Set();
  return items
    .map((m) => {
      const group = byRun.get(m.id);
      if (!group) return historyItem(m);
      if (seen.has(group)) return "";
      seen.add(group);
      return groupItem(
        group,
        items.filter((item) => byRun.get(item.id) === group),
      );
    })
    .join("");
}
const margin = (s) => (s?.high == null ? "" : " ± " + num(s.high - s.mean));
function groupItem(group, members) {
  const latest = members[0],
    stats = group.phases.before[""],
    failed = members.filter((m) => m.result.phases.before.errors > 0).length;
  const cells = runCellList({ ...latest, batch: null }, "");
  const first = members.at(-1);
  cells[0] =
    "<b>" +
    members.length +
    " repetitions</b><em>" +
    esc(when(first.started) + " – " + when(latest.started)) +
    "</em>";
  cells[6] = stats.ops_mean
    ? "<b>" + num(stats.ops_mean.mean) + "</b>" + margin(stats.ops_mean) + " ops/s"
    : "—";
  cells[7] =
    opKeys
      .filter((k) => stats[k + "_p99_median_ms"])
      .map((k) => {
        const s = stats[k + "_p99_median_ms"];
        return "<span>" + num(s.mean) + margin(s) + " ms <em>" + esc(operations[k]) + "</em></span>";
      })
      .join("") || "—";
  const errors = members.reduce((sum, m) => sum + (m.result.phases.before.errors || 0), 0);
  cells[8] = '<span class="' + (errors ? "warn" : "") + '">' + fmt(errors, 0) + "</span>";
  cells[9] = '<span class="tag">Mean ± 95% CI</span>';
  const notes = [
    members.length < 5
      ? members.length + " runs give a wide interval. Aim for five or more repetitions."
      : "",
    failed ? failed + (failed === 1 ? " run" : " runs") + " reported failed operations." : "",
    group.versions.length > 1
      ? "Measured with different DBMetron versions · " + group.versions.join(", ")
      : "",
  ].filter(Boolean);
  return (
    '<section class="runGroup"><details class="run" data-group="' +
    esc(group.id) +
    '"><summary>' +
    joinCells(cells) +
    '</summary><div class="groupBody">' +
    notes.map((n) => '<p class="warn">' + esc(n) + "</p>").join("") +
    '<div class="groupStats"></div><div class="section-title"><h3>Runs in this group</h3><button type="button" class="selectGroup">Select these runs</button></div>' +
    members.map(historyItem).join("") +
    "</div></details></section>"
  );
}
function setupGroups(items, open) {
  $("groupRuns").onchange = () => runs().catch((e) => message(e.message));
  $("groupChoice").hidden = !items.some((m) => m.group);
  document.querySelectorAll("#runs [data-group]").forEach((el) => {
    const group = items.find((m) => m.group?.id === el.dataset.group).group;
    el.querySelector(".selectGroup").onclick = () => selectOnly(group.ids, items);
    const draw = () => {
      const target = el.querySelector(".groupStats");
      if (el.open && !target.childElementCount)
        choosePhase(
          target,
          ["before", "load", "after"].filter((k) => group.phases[k]),
          (section, phase) => groupStats(section, group.phases[phase]),
        );
    };
    el.addEventListener("toggle", draw);
    el.open = open.includes(group.id);
  });
}
function groupStats(section, stats) {
  const names = metricNames();
  const cells = (s) => [
    s.n,
    num(s.mean),
    s.high == null ? "—" : num(s.high - s.mean),
    num(s.low),
    num(s.high),
    num(s.sd),
    s.sd != null && s.mean > 0 ? fmt((100 * s.sd) / s.mean, 1) : "—",
  ];
  const heads = ["N", "Mean", "± 95% CI", "95% low", "95% high", "Sample SD", "CV (%)"];
  const workload = stats[""] || {};
  const main = [
    "ops_mean",
    ...Object.keys(workload).filter((k) => /_p\d+_(median_)?ms$/.test(k)),
    "error_pct",
  ];
  const rest = Object.keys(workload).filter((k) => !main.includes(k));
  const hosts = Object.entries(stats).filter(([ip]) => ip);
  section.innerHTML =
    table(
      ["Metric", ...heads],
      main.filter((k) => workload[k]).map((k) => [names[k] || k, ...cells(workload[k])]),
    ) +
    '<details class="traceGroup"><summary>Resources by node, time and cost</summary>' +
    table(
      ["Scope", "Metric", ...heads],
      [
        ...rest.map((k) => ["Workload", names[k] || k, ...cells(workload[k])]),
        ...hosts.flatMap(([ip, row]) =>
          Object.entries(row).map(([k, s]) => [ip, names[k] || k, ...cells(s)]),
        ),
      ],
    ) +
    '</details><p class="mut">Each run counts once. The interval is a two-sided 95% Student t interval for the mean and assumes independent runs. CV is the sample SD as a percentage of the mean.</p>';
}
