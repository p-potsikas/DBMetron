"use strict";
const $ = (id) => document.getElementById(id);
const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => "&#" + c.charCodeAt(0) + ";");
const fmt = (n, d = 3) =>
  n == null || n === "" ? "—" : Number(n).toLocaleString("el-GR", { maximumFractionDigits: d });
const label = {
  idle: "Σε αναμονή",
  running: "Σε εξέλιξη",
  done: "Ολοκληρώθηκε",
  error: "Σφάλμα",
  cancelled: "Ακυρώθηκε",
  startup: "Εκκίνηση YCSB",
  prepare: "Προετοιμασία",
  load: "Φόρτωση",
  warmup: "Προθέρμανση",
  before: "Πριν",
  transition: "Μετάβαση",
  after: "Μετά",
  settle: "Σταθεροποίηση",
  finish: "Τέλος",
};
let catalog,
  engine,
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
    "/api/" + url + (engine ? "?engine=" + encodeURIComponent(engine) : ""),
    body === undefined
      ? {}
      : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) },
  );
  const data = await res.json().catch(() => ({ error: "Σφάλμα HTTP " + res.status }));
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
  del.title = "Αφαίρεση από τη λίστα";
  del.setAttribute("aria-label", del.title);
  del.onclick = () => {
    tr.remove();
    changed();
  };
  tr.insertCell().append(del);
  $("nodes").append(tr);
}
function setup() {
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
  $("wsel").innerHTML = option("", "Όλοι οι κόμβοι") + cfg.nodes.map((n) => option(n.name)).join("");
  $("count").innerHTML = cfg.nodes.map((n, i) => option(i + 1)).join("");
  if (job.state.active.length) $("count").value = job.state.active.length;
  dirty = false;
  controls();
}
function prepareForm() {
  const t = schema.test;
  $("dbtitle").textContent = "Παράμετροι · " + schema.label;
  $("specificSection").hidden = !schema.specific.length;
  for (const id of ["phases", "common", "specific", "options"]) $(id).replaceChildren();
  for (const k of Object.keys(t)) {
    if (schema.specific.includes(k)) field("specific", k, t[k]);
    else if (["note", "reload"].includes(k)) field("options", k, t[k]);
    else if (!["action", "before", "after", "warmup"].includes(k)) field("common", k, t[k]);
  }
  field("phases", "action", t.action);
  field("phases", "node", { type: "select", label: "Κόμβος μετάβασης", options: {} });
  for (const k of ["warmup", "before", "after"]) field("phases", k, t[k]);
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
  return Object.fromEntries([...Object.keys(schema.test), "node"].map((k) => [k, value($(k))]));
}
async function preview() {
  const current = ++planId;
  if (dirty) {
    $("est").textContent = "Αποθήκευσε πρώτα τις αλλαγές στην υποδομή.";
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
        ? "Η φόρτωση θα αντικαταστήσει τα δεδομένα YCSB."
        : "Θα χρησιμοποιηθούν τα υπάρχοντα δεδομένα.") +
      (Number(data.target)
        ? " Μέτρηση από τον προγραμματισμένο χρόνο έναρξης."
        : " Μέτρηση από την πραγματική έναρξη.");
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
  $("pending").textContent = dirty ? "Μη αποθηκευμένες αλλαγές" : "";
  document
    .querySelectorAll(".edit,#nodes input,#cluster input,#cluster select")
    .forEach((x) => (x.disabled = busy));
  $("start").disabled = off;
  $("stop").disabled = off || !active || job.state.stopped;
  $("nst").disabled = dirty || !active;
  $("chk").disabled = off;
  $("wipe").disabled = off;
  $("run").disabled = off || !active || job.state.stopped;
  $("cancel").disabled = !busy || job.engine !== engine;
  $("engine").disabled = busy || dirty || Object.keys(catalog.engines).length < 2;
}
async function check() {
  $("checks").innerHTML = "<p>Έλεγχος SSH…</p>";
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
          k.warnings.join(" · ") || "Εντάξει",
        ];
      } catch (e) {
        return [n.name, "—", "—", "—", "—", "—", "—", e.message];
      }
    }),
  );
  $("checks").innerHTML = table(
    ["Κόμβος", "CPU", "Threads", "RAM GiB", "Δίσκος GiB", "Mbit/s", "Docker", "Παρατηρήσεις"],
    r,
  );
  $("checks")
    .querySelectorAll("td:last-child")
    .forEach((t) => (t.className = "wraptext" + (t.textContent === "Εντάξει" ? "" : " warn")));
}
async function start(url, params) {
  await api(url, params);
  location.hash = "monitor";
}
function bindActions() {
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
    message("Αποθηκεύτηκαν οι ρυθμίσεις.", false);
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
        "Οριστική διαγραφή δεδομένων " +
          schema.label +
          " στους κόμβους " +
          names.join(", ") +
          ". Συνέχεια;",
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
      !confirm("Θα αντικατασταθούν τα δεδομένα YCSB στο cluster " + schema.label + ". Συνέχεια;")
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
  if (!rows.length) return '<p class="empty">Τα γραφήματα εμφανίζονται μετά το πρώτο δείγμα.</p>';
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
    plot("Ρυθμός εκτέλεσης · ops/s", ["ops"]) +
    plot("p99 · ms", ["read_p99_ms", "update_p99_ms"]) +
    '<p class="mut"><b style="color:var(--teal)">● Read</b>　<b style="color:var(--blue)">● Update</b>　Η σκίαση δείχνει τη μετάβαση.</p>'
  );
}
const hostHeads = [
  "CPU %",
  "RAM MiB",
  "RX Mbit/s",
  "TX Mbit/s",
  "CPU container (πυρήνες)",
  "RAM container MiB",
];
const hostValues = (r, suffix = "") =>
  ["cpu_pct", "ram_used_mib", "rx_mbps", "tx_mbps", "container_cpu_cores", "container_ram_mib"].map(
    (k) => fmt(r[k + suffix]),
  );
function monitor() {
  const r = job.series.at(-1) || {};
  $("phase").textContent = [job.title, label[job.status], label[job.phase]].filter(Boolean).join(" · ");
  $("kpis").innerHTML = [
    ["Ρυθμός · ops/s", r.ops],
    ["Read p99 · ms", r.read_p99_ms],
    ["Update p99 · ms", r.update_p99_ms],
    ["Λάθη διαστήματος", r.errors],
  ]
    .map(([k, v]) => "<div>" + k + "<strong>" + fmt(v) + "</strong></div>")
    .join("");
  $("chart").innerHTML = chart(job.series);
  const latest = Object.values(job.latest);
  $("latest").innerHTML = latest.length
    ? table(
        ["Κόμβος", "Φάση", "Χρόνος (s)", ...hostHeads],
        latest.map((x) => [x.node, label[x.phase], fmt(x.elapsed_s, 1), ...hostValues(x)]),
      )
    : '<p class="empty">Δεν έχουν καταγραφεί πόροι.</p>';
  const log = $("log"),
    bottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 32;
  const content = job.log.join("\n") || "Καμία εργασία ακόμη.";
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
    ? "Ολοκληρώθηκε"
    : m.id === job.run_id && busy
      ? "Σε εξέλιξη"
      : m.status === "cancelled"
        ? "Ακυρώθηκε"
        : "Ημιτελές";
  const action =
    t.action === "add" ? "+ " + t.node : t.action === "remove" ? "− " + t.node : "Σταθερή σύνθεση";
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
  const data = phases.flatMap((k) =>
    Object.entries(resources[k] || {}).map(([n, v]) => [
      label[k],
      n,
      v.samples,
      ...hostValues(v, "_mean"),
    ]),
  );
  const dt = m.started ? new Date(m.started).toLocaleString("el-GR") : m.id;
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
    (m.nodes?.length === 1 ? " κόμβος" : " κόμβοι") +
    "</span><span>" +
    esc(action) +
    '</span><span class="' +
    (m.complete ? "tag" : "warn") +
    '">' +
    state +
    "</span></summary>";
  html += '<p class="mut">' + esc(m.id) + "</p>";
  if (t.note) html += "<p>" + esc(t.note) + "</p>";
  if (m.error) html += '<p class="error">' + esc(m.error) + "</p>";
  for (const [n, e] of Object.entries(warn)) html += '<p class="warn">' + esc(n + " · " + e) + "</p>";
  if (r.transition_seconds != null)
    html +=
      "<p>Μετάβαση " +
      fmt(r.transition_seconds) +
      " s · Δίκτυο κόμβου " +
      fmt(r.network_gb) +
      " GB · " +
      fmt(r.network_mb_s) +
      " MB/s</p>";
  if (summary.length)
    html +=
      "<h3>Απόδοση YCSB</h3>" +
      table(
        [
          "Φάση",
          "Διαστήματα",
          "Μ.Ο. ops/s",
          "Read p99",
          "Read p99 max",
          "Update p99",
          "Update p99 max",
          "Λάθη",
        ],
        summary,
      ) +
      '<p class="mut">p99 σε ms · διάμεσος και μέγιστο των p99 ανά διάστημα. Τα διαστήματα αποδίδονται στη φάση λήξης τους.</p>';
  if (data.length)
    html +=
      "<h3>Μέση χρήση πόρων ανά κόμβο</h3>" +
      table(["Φάση", "Κόμβος", "Δείγματα", ...hostHeads], data) +
      '<p class="mut">Το δίκτυο περιλαμβάνει όλη την κίνηση της διεπαφής. Η παύλα δηλώνει απουσία μέτρησης.</p>';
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
    items.map(historyItem).join("") ||
    '<section class="empty">Δεν υπάρχουν ακόμη αποτελέσματα.</section>';
  document.querySelectorAll(".run").forEach((e) => (e.open = open.includes(e.dataset.run)));
}
async function tick() {
  const key = engine,
    j = await api("job");
  if (key !== engine) return;
  const change = JSON.stringify(j.state) !== JSON.stringify(job.state);
  job = j;
  busy = j.status === "running";
  const st = j.state;
  $("status").className = "state " + j.status;
  $("status").textContent = [j.title, label[j.status]].filter(Boolean).join(" · ");
  $("members").textContent =
    "Μέλη cluster · " + (st.active.join(", ") || "κανένα") + (st.stopped ? " (σε διακοπή)" : "");
  $("dataset").textContent = "Δεδομένα · " + (st.dataset ? st.dataset.gb + " GB" : "—");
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
async function selectEngine(key) {
  engine = key;
  schema = catalog.engines[key];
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
  $("interval").textContent = "Δειγματοληψία · " + catalog.interval + " s";
  $("engine").innerHTML = Object.entries(catalog.engines)
    .map(([key, v]) => option(key, v.label))
    .join("");
  bindActions();
  await selectEngine(catalog.default);
  async function poll() {
    try {
      await tick();
    } catch (e) {
      $("status").textContent = "Αδυναμία ενημέρωσης";
      $("status").className = "state error";
    }
    setTimeout(poll, 2000);
  }
  setTimeout(poll, 2000);
}
init().catch((e) => message(e.message));
