"use strict";
const $ = (id) => document.getElementById(id);
const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => "&#" + c.charCodeAt(0) + ";");
const fmt = (n, d = 3) =>
  n == null || n === "" ? "—" : Number(n).toLocaleString("en-US", { maximumFractionDigits: d });
const label = {
  idle: "Idle",
  running: "Running",
  done: "Completed",
  error: "Failed",
  cancelled: "Cancelled",
  startup: "Starting YCSB",
  prepare: "Preparing",
  load: "Loading data",
  warmup: "Warmup",
  before: "Baseline",
  transition: "Transition",
  after: "After change",
  settle: "Settling",
  finish: "Finished",
};
let catalog,
  engine,
  mode = "ip",
  connecting = false,
  schema,
  cfg,
  job = { state: { active: [] }, status: "idle" },
  dirty = false,
  busy = false,
  previous = "",
  planId = 0;
const option = (v, name = v) => '<option value="' + esc(v) + '">' + esc(name) + "</option>";
const table = (heads, rows) =>
  '<div class="scroll"><table><thead><tr>' +
  heads.map((h) => "<th>" + esc(h) + "</th>").join("") +
  "</tr></thead><tbody>" +
  rows.map((r) => "<tr>" + r.map((v) => "<td>" + esc(v) + "</td>").join("") + "</tr>").join("") +
  "</tbody></table></div>";
function message(msg = "", error = true) {
  $("msg").hidden = !msg;
  $("msg").className = error ? "error" : "";
  $("msg").textContent = msg;
}
async function api(url, body) {
  const res = await fetch(
    "/api/" + url + (engine ? "?engine=" + encodeURIComponent(engine) + "&mode=" + mode : ""),
    body === undefined
      ? {}
      : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) },
  );
  const data = await res.json().catch(() => ({ error: "HTTP error " + res.status }));
  if (!res.ok) throw Error(data.error);
  return data;
}
function bind(id, fn) {
  $(id).onclick = async () => {
    message();
    $(id).disabled = true;
    try {
      await fn();
      await tick();
    } catch (e) {
      message(e.message);
    } finally {
      $(id).disabled = false;
      controls();
    }
  };
}
function page() {
  let id = location.hash.slice(1);
  if (!["setup", "experiment", "monitor", "results"].includes(id)) id = "setup";
  document.querySelectorAll("article").forEach((a) => (a.hidden = a.id !== id));
  document
    .querySelectorAll("nav a")
    .forEach((a) => a.toggleAttribute("aria-current", a.hash === "#" + id));
  if (id === "results") runs().catch((e) => message(e.message));
  if (id === "experiment") preview();
  if (id === "monitor" && job.series) monitor();
  window.scrollTo(0, 0);
}
function input(s, id, v) {
  const tag = s.type === "select" ? "select" : "input";
  const el = document.createElement(tag);
  el.setAttribute("aria-label", s.label);
  if (id) el.id = id;
  if (tag === "select")
    el.innerHTML = Object.entries(s.options)
      .map(([v, n]) => option(v, n))
      .join("");
  else el.type = s.type;
  if (s.type === "number") {
    el.min = s.min;
    el.max = s.max;
    el.step = 1;
  }
  if (s.type === "checkbox") el.checked = v ?? s.default;
  else el.value = v ?? s.default;
  return el;
}
function field(dest, k, s, val) {
  const l = document.createElement("label"),
    el = input(s, k, val);
  if (s.type === "checkbox") {
    l.className = "check";
    l.append(el, s.label);
  } else l.append(s.label, el);
  $(dest).append(l);
  return el;
}
const value = (e) => (e.type === "checkbox" ? e.checked : e.value);
function changed() {
  message();
  dirty = true;
  $("checks").replaceChildren();
  controls();
}
function row(node) {
  const tr = document.createElement("tr");
  for (const [k, s] of Object.entries(schema.node)) {
    const el = input(s, null, node[k]);
    el.dataset.f = k;
    tr.insertCell().append(el);
  }
  const del = document.createElement("button");
  del.className = "red edit";
  del.textContent = "×";
  del.title = "Remove from list";
  del.setAttribute("aria-label", del.title);
  del.onclick = () => {
    tr.remove();
    changed();
  };
  tr.insertCell().append(del);
  $("nodes").append(tr);
}
function ipHints() {
  const ssh = $("sshEnabled").checked;
  $("sshLogin").hidden = !ssh;
  $("sshInfo").textContent = ssh
    ? "The controller needs SSH key access. Each node needs Python 3 and iproute2."
    : schema.protocol + " alone provides throughput, latency, and error counts.";
}
function setupIP() {
  $("portName").textContent = schema.protocol + " port";
  $("ips").value = cfg.nodes.map((n) => n.ip).join("\n");
  $("cqlPort").value = cfg.cluster.port;
  $("sshEnabled").checked = !!cfg.cluster.ssh_user;
  $("sshUser").value = cfg.cluster.ssh_user || "";
  ipHints();
  dirty = false;
  const known = cfg.nodes[0]?.known_nodes;
  $("connected").innerHTML = cfg.nodes.length
    ? "<hr><h2>" +
      esc(cfg.cluster.name) +
      "</h2>" +
      table(
        ["Node IP", "Port", "Version", "Datacenter", "Host metrics"],
        cfg.nodes.map((n) => [n.ip, n.port, n.version, n.datacenter, n.user ? "SSH" : "Off"]),
      ) +
      (known > cfg.nodes.length
        ? '<p class="warn">The database reports ' +
          known +
          " nodes. The driver may contact other cluster members. Enter all node IPs to collect metrics from every host.</p>"
        : "")
    : "";
  controls();
}
async function connect() {
  const ssh = $("sshEnabled").checked;
  if (ssh && !$("sshUser").value.trim()) throw Error("Enter the SSH username.");
  connecting = true;
  controls();
  try {
    const reply = await api("connect", {
      ips: $("ips").value,
      port: $("cqlPort").value,
      ssh_user: ssh ? $("sshUser").value.trim() : "",
    });
    cfg = reply;
    setupIP();
    message("Connected to all listed nodes. Connection settings saved.", false);
  } catch (e) {
    dirty = true;
    throw e;
  } finally {
    connecting = false;
    controls();
  }
}
function setup() {
  const ip = mode === "ip";
  $("modeIp").setAttribute("aria-pressed", String(ip));
  $("modeManaged").setAttribute("aria-pressed", String(!ip));
  $("modeIp").hidden = !catalog.ip_engines[engine];
  $("managedPanel").hidden = $("manageActions").hidden = ip;
  $("ipPanel").hidden = !ip;
  $("subtitle").textContent = ip
    ? "Connect to an existing " + schema.label + " cluster over " + schema.protocol + "."
    : "DBMetron creates and manages Docker containers over SSH.";
  if (ip) {
    setupIP();
    return;
  }

  $("nodes").replaceChildren();
  $("cluster").replaceChildren();
  $("nodeHead").innerHTML =
    "<tr>" +
    Object.values(schema.node)
      .map((s) => "<th>" + esc(s.label) + "</th>")
      .join("") +
    "<th></th></tr>";
  cfg.nodes.forEach(row);
  for (const [k, s] of Object.entries(schema.cluster)) field("cluster", "c_" + k, s, cfg.cluster[k]);
  $("hint").textContent = schema.hint;
  $("wsel").innerHTML = option("", "All nodes") + cfg.nodes.map((n) => option(n.name)).join("");
  $("count").innerHTML = cfg.nodes.map((n, i) => option(i + 1)).join("");
  if (job.state.active.length) $("count").value = job.state.active.length;
  dirty = false;
  controls();
}
function prepareForm() {
  const t = schema.test;
  $("dbtitle").textContent = "Settings · " + schema.label;
  $("specificSection").hidden = !schema.specific.length;
  for (const id of ["phases", "common", "specific", "options"]) $(id).replaceChildren();
  for (const k of Object.keys(t)) {
    if (schema.specific.includes(k)) field("specific", k, t[k]);
    else if (["note", "reload"].includes(k)) field("options", k, t[k]);
    else if (!["action", "before", "after", "warmup"].includes(k)) field("common", k, t[k]);
  }
  field("phases", "action", t.action);
  field("phases", "node", { type: "select", label: "Target node", options: {} });
  for (const k of ["warmup", "before", "after"]) field("phases", k, t[k]);
  for (const key of ["action", "node", "after"]) $(key).parentElement.hidden = mode === "ip";
  if (mode === "ip") $("before").parentElement.firstChild.textContent = "Measurement duration (s)";
  $("testDestination").hidden = mode !== "ip";
  targets();
}
function targets() {
  const action = $("action").value,
    active = job.state.active,
    old = $("node").value;
  const list = cfg.nodes.filter(
    (n) =>
      action !== "none" &&
      active.includes(n.name) === (action === "remove") &&
      !(schema.seed && n.name === active[0]),
  );
  $("node").innerHTML = list.map((n) => option(n.name)).join("") || option("", "—");
  if (list.some((n) => n.name === old)) $("node").value = old;
  $("node").disabled = !list.length;
  $("after").disabled = action === "none";
}
function test() {
  return {
    profile: cfg.profile,
    ...Object.fromEntries([...Object.keys(schema.test), "node"].map((k) => [k, value($(k))])),
  };
}
async function preview() {
  const current = ++planId;
  if (dirty) {
    $("est").textContent = "Save your changes in Infrastructure first.";
    return;
  }
  const data = test();
  try {
    const p = await api("plan", data);
    if (current !== planId) return;
    $("est").textContent =
      p.estimate +
      " " +
      (p.load
        ? mode === "ip"
          ? "DBMetron will create a separate " +
            schema.namespace_label +
            " named dbmetron_… and keep existing data."
          : "Loading a fresh dataset will replace the entire ycsb keyspace."
        : "DBMetron will reuse the existing dataset.") +
      (Number(data.target)
        ? " Latency is measured from the scheduled start time."
        : " Latency is measured from the actual start time.");
  } catch (e) {
    if (current === planId) $("est").textContent = e.message;
  }
}
function controls() {
  const n = $("nodes").children.length,
    active = job.state.active.length,
    saved = cfg.nodes.length > 0;
  const off = dirty || busy || !saved;
  $("nodeCount").textContent = n;
  $("noNodes").hidden = n > 0;
  $("pending").textContent = dirty ? "Unsaved changes" : "";
  document
    .querySelectorAll(".edit,#nodes input,#cluster input,#cluster select")
    .forEach((x) => (x.disabled = busy));
  $("start").disabled = off;
  $("stop").disabled = off || !active || job.state.stopped;
  $("nst").disabled = dirty || !active;
  $("chk").disabled = off;
  $("wipe").disabled = off;
  $("run").disabled = off || !active || job.state.stopped;
  $("cancel").disabled = !busy || job.engine !== (mode === "ip" ? engine + ".ip" : engine);
  $("modeIp").disabled = $("modeManaged").disabled = busy || connecting;
  $("connect").disabled = busy || connecting;
  for (const key of ["ips", "cqlPort", "sshEnabled", "sshUser"]) $(key).disabled = busy || connecting;
  $("ipStatus").textContent = connecting
    ? "Checking connections…"
    : dirty
      ? "Connection check required"
      : saved
        ? "Saved IPs · " + cfg.nodes.length
        : "";
  $("connected").hidden = dirty;
  $("toExperiment").hidden = !saved || dirty || connecting;
  if (mode === "ip") {
    $("run").disabled = off || connecting || job.state.profile !== cfg.profile;
    $("testDestination").textContent =
      "Nodes · " +
      schema.protocol +
      " · " +
      (cfg.nodes.map((n) => n.ip).join(", ") || "No connection configured");
    if (!connecting && !dirty && job.state.profile && cfg.profile !== job.state.profile) {
      $("ipStatus").textContent = $("testDestination").textContent =
        "The connection profile has changed. Refresh the page.";
      $("toExperiment").hidden = true;
      $("connected").hidden = true;
    }
  }
  $("engine").disabled = busy || connecting || dirty || Object.keys(catalog.engines).length < 2;
}
async function check() {
  $("checks").innerHTML = "<p>Checking SSH access…</p>";
  const r = await Promise.all(
    cfg.nodes.map(async (n) => {
      try {
        const k = await api("check", { name: n.name });
        return [
          n.name,
          k.cpu,
          k.threads,
          k.ram,
          k.free,
          k.speed,
          k.docker,
          k.warnings.join(" · ") || "OK",
        ];
      } catch (e) {
        return [n.name, "—", "—", "—", "—", "—", "—", e.message];
      }
    }),
  );
  $("checks").innerHTML = table(
    ["Node", "CPU", "Threads", "RAM (GiB)", "Free disk (GB)", "Mbit/s", "Docker", "Checks"],
    r,
  );
  $("checks")
    .querySelectorAll("td:last-child")
    .forEach((t) => (t.className = "wraptext" + (t.textContent === "OK" ? "" : " warn")));
}
async function start(url, params) {
  await api(url, params);
  location.hash = "monitor";
}
function bindActions() {
  for (const [id, m] of [
    ["modeIp", "ip"],
    ["modeManaged", "managed"],
  ])
    $(id).onclick = async () => {
      if (m === mode || busy || connecting) return;
      if (dirty && !confirm("Discard unsaved changes?")) return;
      message();
      try {
        await selectEngine(engine, m);
      } catch (e) {
        message(e.message);
      }
    };
  $("ipPanel").oninput = () => {
    ipHints();
    changed();
  };
  bind("connect", connect);
  bind("bulk", () => {
    const ips = $("bulkIps")
      .value.trim()
      .split(/[,;\s]+/)
      .filter(Boolean);
    const user = $("bulkUser").value.trim();
    const seen = new Set([...$("nodes").querySelectorAll('[data-f="ip"]')].map((e) => e.value.trim()));
    const names = new Set(
      [...$("nodes").querySelectorAll('[data-f="name"]')].map((e) => e.value.trim()),
    );
    if (!ips.length || !user) throw Error("Enter the node IP addresses and the SSH username.");
    for (const ip of ips) {
      if (
        !/^([0-9]{1,3}\.){3}[0-9]{1,3}$/.test(ip) ||
        ip.split(".").some((x) => Number(x) > 255 || String(Number(x)) !== x)
      )
        throw Error("Invalid IPv4 address · " + ip);
      if (seen.has(ip)) throw Error("Duplicate IP address · " + ip);
      seen.add(ip);
    }
    let i = 1;
    for (const ip of ips) {
      while (names.has("node" + i)) i++;
      row({ name: "node" + i++, ip, user });
    }
    $("bulkIps").value = "";
    changed();
  });
  bind("add", () => {
    const taken = [...$("nodes").querySelectorAll('[data-f="name"]')].map((e) => e.value);
    let i = 1;
    while (taken.includes("node" + i)) i++;
    row({ name: "node" + i });
    changed();
    $("nodes").lastElementChild.querySelector('[data-f="ip"]').focus();
  });
  bind("save", async () => {
    const nodes = [...$("nodes").children].map((tr) =>
      Object.fromEntries([...tr.querySelectorAll("[data-f]")].map((e) => [e.dataset.f, value(e)])),
    );
    const cluster = Object.fromEntries(Object.keys(schema.cluster).map((k) => [k, value($("c_" + k))]));
    cfg = await api("config", { engine, nodes, cluster });
    setup();
    targets();
    message("Settings saved.", false);
  });
  $("cluster").oninput = $("nodes").oninput = changed;
  bind("chk", check);
  bind("start", () => start("cluster/start", { count: $("count").value }));
  bind("stop", () => start("cluster/stop", {}));
  bind("nst", async () => {
    $("nstat").hidden = false;
    $("nstat").textContent = (await api("cluster/status", {})).text;
  });
  bind("wipe", async () => {
    const v = $("wsel").value,
      names = v ? [v] : cfg.nodes.map((n) => n.name);
    if (
      confirm(
        "Permanently delete all data for " +
          schema.label +
          " on these nodes · " +
          names.join(", ") +
          ". This cannot be undone. Continue?",
      )
    )
      await start("cluster/wipe", { names });
  });
  $("experiment").oninput = () => {
    targets();
    preview();
  };
  bind("run", async () => {
    const data = test(),
      p = await api("plan", data);
    if (
      p.load &&
      !confirm(
        mode === "ip"
          ? "Create a new " +
              schema.namespace_label +
              " named dbmetron_… on cluster " +
              cfg.cluster.name +
              " and load " +
              data.gb +
              " GB of data? The " +
              schema.namespace_label +
              " will remain after the experiment."
          : "Replace the entire ycsb keyspace on cluster " +
              cfg.cluster.name +
              " and clear its snapshots? This cannot be undone.",
      )
    )
      return;
    await start("test", { ...data, confirm_load: p.load });
  });
  bind("cancel", () => api("cancel", {}));
  bind("refresh", runs);
  $("engine").onchange = async () => {
    try {
      await selectEngine($("engine").value);
    } catch (e) {
      message(e.message);
    }
  };
  window.addEventListener("hashchange", () => {
    message();
    page();
  });
}
function chart(rows) {
  if (!rows.length) return '<p class="empty">Charts will appear after the first sample.</p>';
  const start = rows[0].sec,
    last = rows.at(-1).sec;
  const x = (t) => 78 + ((t - start) / Math.max(1, last - start)) * 904;
  function plot(title, keys) {
    const max = Math.max(...rows.flatMap((r) => keys.map((k) => r[k] || 0))) || 1;
    const y = (v) => 120 - (v / max) * 100;
    let s = '<svg viewBox="0 0 1000 148" role="img" aria-label="' + title + '">';
    for (const v of [0, max / 2, max])
      s +=
        '<path d="M78 ' +
        y(v) +
        ' H982" stroke="var(--line)"/><text x="69" y="' +
        (y(v) + 4) +
        '" text-anchor="end">' +
        fmt(v, 2) +
        "</text>";
    const tr = rows.filter((r) => r.phase === "transition");
    if (tr.length)
      s +=
        '<rect x="' +
        x(tr[0].sec) +
        '" y="12" height="108" width="' +
        Math.max(3, x(tr.at(-1).sec) - x(tr[0].sec)) +
        '" fill="#edb34d" opacity=".18"/>';
    keys.forEach((key, i) => {
      let path = "",
        pen = false;
      for (const r of rows) {
        if (r[key] == null) {
          pen = false;
          continue;
        }
        path += (pen ? "L" : "M") + x(r.sec) + " " + y(r[key]) + " ";
        pen = true;
      }
      const color = i ? "var(--blue)" : "var(--teal)";
      s += '<path fill="none" stroke="' + color + '" stroke-width="2.4" d="' + path + '"/>';
      if (rows.length < 80)
        for (const r of rows)
          if (r[key] != null)
            s +=
              '<circle cx="' +
              x(r.sec) +
              '" cy="' +
              y(r[key]) +
              '" r="3" fill="' +
              color +
              '"><title>' +
              r.sec +
              " s · " +
              fmt(r[key]) +
              "</title></circle>";
    });
    return (
      "<h3>" +
      title +
      '</h3><div class="scroll">' +
      s +
      '<text x="78" y="141">' +
      start +
      ' s</text><text x="982" y="141" text-anchor="end">' +
      last +
      " s</text></svg></div>"
    );
  }
  return (
    plot("Throughput · ops/s", ["ops"]) +
    plot("p99 · ms", ["read_p99_ms", "update_p99_ms"]) +
    '<p class="mut"><b style="color:var(--teal)">● Read</b> &nbsp; <b style="color:var(--blue)">● Update</b> &nbsp; Shading marks the topology change.</p>'
  );
}
const hostHeads = [
  "CPU (%)",
  "RAM (MiB)",
  "RX (Mbit/s)",
  "TX (Mbit/s)",
  "Container CPU (cores)",
  "Container RAM (MiB)",
];
const hostValues = (r, suffix = "") =>
  ["cpu_pct", "ram_used_mib", "rx_mbps", "tx_mbps", "container_cpu_cores", "container_ram_mib"].map(
    (k) => fmt(r[k + suffix]),
  );
function monitor() {
  const r = job.series.at(-1) || {};
  $("phase").textContent = [job.title, label[job.status], label[job.phase]].filter(Boolean).join(" · ");
  $("kpis").innerHTML = [
    ["Throughput · ops/s", r.ops],
    ["Read p99 · ms", r.read_p99_ms],
    ["Update p99 · ms", r.update_p99_ms],
    ["Interval errors", r.errors],
  ]
    .map(([k, v]) => "<div>" + k + "<strong>" + fmt(v) + "</strong></div>")
    .join("");
  $("chart").innerHTML = chart(job.series);
  const latest = Object.values(job.latest);
  const columns = mode === "ip" ? 4 : hostHeads.length;
  $("latest").innerHTML = latest.length
    ? table(
        ["Node", "Phase", "Time (s)", ...hostHeads.slice(0, columns)],
        latest.map((x) => [
          x.node,
          label[x.phase],
          fmt(x.elapsed_s, 1),
          ...hostValues(x).slice(0, columns),
        ]),
      )
    : '<p class="empty">No host metrics recorded.</p>';
  $("resourceHelp").textContent =
    mode === "ip"
      ? cfg.cluster.ssh_user
        ? "SSH metrics cover the entire Linux host."
        : "Enable SSH monitoring in Infrastructure to collect CPU, RAM, and network metrics."
      : "CPU, RAM, and network metrics cover the host. The last two columns show container metrics when cgroup v2 is available.";
  const log = $("log"),
    bottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 32;
  const content = job.log.join("\n") || "No jobs yet.";
  if (log.textContent !== content) {
    log.textContent = content;
    if (bottom) log.scrollTop = log.scrollHeight;
  }
}
function historyItem(m) {
  const t = m.test || {},
    r = m.result || {},
    ph = r.phases || {},
    resources = r.resources || {},
    warn = r.monitor_warnings || {};
  const state = m.complete
    ? "Completed"
    : m.id === job.run_id && busy
      ? "Running"
      : m.status === "cancelled"
        ? "Cancelled"
        : "Incomplete";
  const action =
    t.action === "add" ? "+ " + t.node : t.action === "remove" ? "− " + t.node : "Fixed topology";
  const phases = ["before", "transition", "after"];
  const summary = phases
    .filter((k) => ph[k])
    .map((k) => {
      const p = ph[k];
      return [
        label[k],
        p.intervals,
        fmt(p.ops_mean),
        fmt(p.read_p99_median_ms, 4),
        fmt(p.read_p99_worst_ms),
        fmt(p.update_p99_median_ms, 4),
        fmt(p.update_p99_worst_ms),
        fmt(p.errors),
      ];
    });
  const columns = m.connection_mode === "ip" ? 4 : hostHeads.length;
  const data = phases.flatMap((k) =>
    Object.entries(resources[k] || {}).map(([n, v]) => [
      label[k],
      n,
      v.samples,
      ...hostValues(v, "_mean").slice(0, columns),
    ]),
  );
  const dt = m.started ? new Date(m.started).toLocaleString("en-US") : m.id;
  let html =
    '<section><details class="run" data-run="' +
    esc(m.id) +
    '"><summary><strong>' +
    esc(dt) +
    "</strong><span>" +
    esc(m.database) +
    "</span><span>" +
    esc(t.workload) +
    " · " +
    fmt(t.gb) +
    " GB · " +
    fmt(m.nodes?.length) +
    (m.nodes?.length === 1 ? " node" : " nodes") +
    "</span><span>" +
    esc(action) +
    '</span><span class="' +
    (m.complete ? "tag" : "warn") +
    '">' +
    state +
    "</span></summary>";
  html += '<p class="mut">' + esc(m.id) + "</p>";
  if (m.connection_mode === "ip") {
    html +=
      '<p class="mut">IP connection · ' +
      esc((m.nodes || []).map((n) => n.ip).join(", ")) +
      " · " +
      esc(t.keyspace) +
      "</p>";
    if (m.measurement?.host_monitoring === false)
      html += '<p class="mut">YCSB metrics only. SSH monitoring was disabled.</p>';
  }
  if (t.note) html += "<p>" + esc(t.note) + "</p>";
  if (m.error) html += '<p class="error">' + esc(m.error) + "</p>";
  for (const [n, e] of Object.entries(warn)) html += '<p class="warn">' + esc(n + " · " + e) + "</p>";
  if (r.transition_seconds != null)
    html +=
      "<p>Transition · " +
      fmt(r.transition_seconds) +
      " s · Node traffic · " +
      fmt(r.network_gb) +
      " GB · " +
      fmt(r.network_mb_s) +
      " MB/s</p>";
  if (summary.length)
    html +=
      "<h3>YCSB performance</h3>" +
      table(
        [
          "Phase",
          "Intervals",
          "Mean ops/s",
          "Read p99 median",
          "Read p99 max",
          "Update p99 median",
          "Update p99 max",
          "Errors",
        ],
        summary,
      ) +
      '<p class="mut">Latency is in milliseconds. Each phase shows the median and maximum of its interval p99 values. Intervals belong to the phase in which they end.</p>';
  if (data.length)
    html +=
      "<h3>Average resource usage by node</h3>" +
      table(["Phase", "Node", "Samples", ...hostHeads.slice(0, columns)], data) +
      '<p class="mut">Network metrics include all traffic on the interface. A dash indicates a missing measurement.</p>';
  return (
    html +
    '<div class="actions links">' +
    m.files
      .map(
        (f) =>
          '<a download href="/api/runs/' +
          encodeURIComponent(m.id) +
          "/" +
          encodeURIComponent(f) +
          '">' +
          esc(f) +
          "</a>",
      )
      .join("") +
    "</div></details></section>"
  );
}
async function runs() {
  const items = await api("runs"),
    open = [...document.querySelectorAll(".run[open]")].map((e) => e.dataset.run);
  $("runs").innerHTML =
    items.map(historyItem).join("") || '<section class="empty">No results yet.</section>';
  document.querySelectorAll(".run").forEach((e) => (e.open = open.includes(e.dataset.run)));
}
async function tick() {
  const key = engine,
    previousMode = mode,
    j = await api("job");
  if (key !== engine || previousMode !== mode) return;
  const change = JSON.stringify(j.state) !== JSON.stringify(job.state);
  job = j;
  busy = j.status === "running";
  const st = j.state;
  $("status").className = "state " + j.status;
  $("status").textContent = [j.title, label[j.status]].filter(Boolean).join(" · ");
  $("members").textContent =
    (mode === "ip" ? "Node IPs · " : "Cluster members · ") +
    (st.active.join(", ") || "none") +
    (st.stopped ? " (stopped)" : "");
  $("dataset").textContent = "Dataset · " + (st.dataset ? st.dataset.gb + " GB" : "—");
  if (change) {
    targets();
    if (st.active.length) $("count").value = st.active.length;
    if (!$("experiment").hidden) preview();
  }
  controls();
  if (!$("monitor").hidden) monitor();
  const id = j.status + j.run_id;
  if (id !== previous && !$("results").hidden) await runs();
  previous = id;
}
async function selectEngine(key, requestedMode = mode) {
  engine = key;
  mode = catalog.ip_engines[key] && requestedMode === "ip" ? "ip" : "managed";
  try {
    localStorage.setItem("dbmetron.mode", mode);
  } catch {
    /* Storage is optional. */
  }
  schema = mode === "ip" ? catalog.ip_engines[key] : catalog.engines[key];
  cfg = await api("config");
  $("engine").value = key;
  $("checks").replaceChildren();
  $("nstat").hidden = true;
  setup();
  prepareForm();
  await tick();
  page();
}
async function init() {
  catalog = await api("engines");
  $("ver").textContent = "v" + catalog.version;
  $("interval").textContent = "Sampling interval · " + catalog.interval + " s";
  $("engine").innerHTML = Object.entries(catalog.engines)
    .map(([key, v]) => option(key, v.label))
    .join("");
  bindActions();
  let preference = "ip";
  try {
    preference = localStorage.getItem("dbmetron.mode") || "ip";
  } catch {
    /* Use the default mode. */
  }
  const profile = new URLSearchParams(location.search).get("profile");
  if (["ip", "monitor", "managed"].includes(profile)) {
    preference = profile === "managed" ? "managed" : "ip";
    history.replaceState(null, "", location.pathname + location.hash);
  }
  const activeMode = catalog.running ? (catalog.running.endsWith(".ip") ? "ip" : "managed") : preference;
  await selectEngine(catalog.running?.split(".")[0] || catalog.default, activeMode);
  if (!catalog.running && profile === "monitor") {
    $("sshEnabled").checked = true;
    ipHints();
  }
  async function poll() {
    try {
      await tick();
    } catch (e) {
      $("status").textContent = "Could not refresh status";
      $("status").className = "state error";
    }
    setTimeout(poll, 2000);
  }
  setTimeout(poll, 2000);
}
init().catch((e) => message(e.message));
