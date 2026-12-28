"use strict";

// Protocol deviation, speedup and scaling efficiency. The controller groups comparable runs.
const signed = (v) =>
  Number.isFinite(v)
    ? (v > 0 ? "+" : v < 0 ? "−" : "") + fmt(Math.abs(v), Math.abs(v) < 10 ? 1 : 0) + "%"
    : "—";
const estimate = (s) => (s ? num(s.mean) + margin(s) : "—");

function protocolName(r) {
  return (
    modeNames[r.protocol] +
    [
      r.seconds ? r.seconds + " s" : "",
      r.operations && r.protocol !== "coverage" ? fmt(r.operations, 0) + " ops" : "",
      r.order ? r.order + " order" : "",
      r.warmup ? r.warmup + " s warmup" : "",
      r.note,
    ]
      .filter(Boolean)
      .map((text) => " · " + text)
      .join("")
  );
}
function sharedSetup(rows, parts = []) {
  const r = rows[0];
  const threads = [...new Set(rows.map((row) => row.threads))];
  return [
    mixDescription(r),
    r.distribution,
    r.gb + " GB",
    "RF " + r.rf,
    r.cl,
    threads.join(" / ") + " threads",
    ...parts,
  ]
    .filter(Boolean)
    .join(" · ");
}
function protocolTable({ rows }) {
  const ops = opKeys.filter((op) => rows.some((r) => r.stats[op + "_p99_median_ms"]));
  return (
    "<p>" +
    esc(
      sharedSetup(rows, [
        rows[0].nodes + (rows[0].nodes === 1 ? " node" : " nodes"),
        rows[0].target ? fmt(rows[0].target, 0) + " target ops/s" : "Maximum rate",
      ]),
    ) +
    "</p>" +
    table(
      [
        "Protocol",
        "Runs",
        "Throughput (ops/s)",
        "Throughput deviation",
        ...ops.flatMap((op) => [operations[op] + " p99 (ms)", operations[op] + " p99 deviation"]),
      ],
      rows.map((r, i) => {
        const deviation = (key) => (i ? signed(r.deviation[key]) : "Reference");
        return [
          protocolName(r),
          r.ids.length,
          estimate(r.stats.ops_mean),
          deviation("ops_mean"),
          ...ops.flatMap((op) => [
            estimate(r.stats[op + "_p99_median_ms"]),
            deviation(op + "_p99_median_ms"),
          ]),
        ];
      }),
    )
  );
}
function scalingTable({ rows }) {
  const phases = { before: "Run", load: "Load" };
  const body = Object.entries(phases).flatMap(([key, name]) =>
    rows
      .filter((r) => r.phases[key]?.speedup != null)
      .map((r) => {
        const s = r.phases[key];
        return [
          name,
          r.nodes,
          (key === "load" ? r.load_threads : r.threads) + (r.note ? " · " + r.note : ""),
          r.ids.length,
          estimate(s),
          fmt(s.speedup, 2) + "×",
          fmt(r.nodes / rows[0].nodes, 2) + "×",
          fmt(s.efficiency_pct, 1) + "%",
        ];
      }),
  );
  // Several setups can share a node count. The line then follows the one with the most runs.
  const first = rows.filter((r, i) => rows.findIndex((other) => other.nodes === r.nodes) === i);
  const curves = Object.entries(phases).map(([key, name], i) => ({
    name,
    color: chartColor(i),
    values: first.map((r) => [r.nodes, r.phases[key]?.speedup]),
  }));
  curves.push({
    name: "Ideal",
    color: "var(--mut)",
    values: first.map((r) => [r.nodes, r.nodes / rows[0].nodes]),
  });
  return (
    "<p>" +
    esc(sharedSetup(rows, ["Maximum rate"])) +
    "</p>" +
    table(
      [
        "Phase",
        "Nodes",
        "Threads",
        "Runs",
        "Throughput (ops/s)",
        "Speedup",
        "Ideal speedup",
        "Scaling efficiency",
      ],
      body,
    ) +
    '<div class="lineGrid">' +
    lineFigure("Speedup", curves, "Cassandra nodes") +
    "</div>"
  );
}
function renderIndicators(items) {
  const el = $("indicators"),
    protocols = items.filter((m) => m.protocols).map((m) => m.protocols),
    scaling = items.filter((m) => m.scaling).map((m) => m.scaling);
  el.hidden = !items.some((m) => m.complete && !m.kind);
  // Keep the choice of the user when the page refreshes.
  if (!el.childElementCount) el.open = protocols.length + scaling.length > 0;
  el.innerHTML =
    "<summary><strong>Protocol deviation and scaling</strong> · " +
    protocols.length +
    (protocols.length === 1 ? " protocol comparison" : " protocol comparisons") +
    " · " +
    scaling.length +
    (scaling.length === 1 ? " scaling comparison" : " scaling comparisons") +
    "</summary><h3>Throughput and p99 deviation between protocols</h3>" +
    (protocols.map(protocolTable).join("") ||
      '<p class="mut">Run the same workload, distribution, dataset, nodes and threads in two execution modes, for example Time-based and Full Dataset Coverage. Full Dataset Coverage uses Workload C with uniform distribution.</p>') +
    "<h3>Speedup and scaling efficiency</h3>" +
    (scaling.map(scalingTable).join("") ||
      '<p class="mut">Run the same experiment without a target rate on clusters with a different number of nodes. Keep the dataset, replication factor and node hardware the same.</p>') +
    '<p class="mut">Values are means over completed runs, ± the 95% interval when there are repetitions. p99 is the median interval p99. The first row is the reference.</p>';
}
