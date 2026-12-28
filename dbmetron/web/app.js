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
  tune_load: "Load calibration",
  tune_benchmark: "Benchmark calibration",
  reset: "Resetting benchmark data",
  cold: "Cold start",
  startup: "Starting YCSB",
  benchmark: "Benchmark sweep",
  inventory: "Reading hardware",
  observe: "Recording",
  prepare: "Preparing",
  load: "Load",
  warmup: "Warmup",
  before: "Run · Baseline",
  transition: "Transition",
  after: "After change",
  settle: "Settling",
  finish: "Finished",
};
let sshSession = "";
let catalog,
  engine,
  mode = "ip",
  connecting = false,
  provisioning = false,
  review = null,
  schema,
  cfg,
  job = { state: { active: [] }, status: "idle" },
  dirty = false,
  busy = false,
  previous = "",
  planId = 0;
const option = (v, name = v) => '<option value="' + esc(v) + '">' + esc(name) + "</option>";
// Right-align plain numbers so that their digits line up.
const figure = (v) => /^(-?[\d,]+(\.\d+)?|—)$/.test(String(v));
const table = (heads, rows) =>
  '<div class="scroll"><table><thead><tr>' +
  heads
    .map(
      (h, i) =>
        "<th" + (rows.length && figure(rows[0][i]) ? ' class="num"' : "") + ">" + esc(h) + "</th>",
    )
    .join("") +
  "</tr></thead><tbody>" +
  rows
    .map(
      (r) =>
        "<tr>" +
        r.map((v) => "<td" + (figure(v) ? ' class="num"' : "") + ">" + esc(v) + "</td>").join("") +
        "</tr>",
    )
    .join("") +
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
      : {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            ...(sshSession ? { "X-DBMetron-SSH": sshSession } : {}),
          },
          body: JSON.stringify(body),
        },
  );
  const data = await res.json().catch(() => ({ error: "HTTP error " + res.status }));
  if (!res.ok) {
    if (data.error?.startsWith("SSH session expired")) sshSession = "";
    throw Error(data.error);
  }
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
  if (cfg) renderLock();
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
  clearReview();
  message();
  dirty = true;
  $("checks").replaceChildren();
  controls();
}
function passwordField(title) {
  const el = document.createElement("input");
  el.type = "password";
  el.autocomplete = "new-password";
  el.maxLength = 1024;
  el.placeholder = title;
  el.setAttribute("aria-label", title);
  return el;
}
async function signIn(field, ip, user, ssh_port, ssh_key) {
  if (!field.value) return;
  if (ssh_key) throw Error("Choose either an SSH password or a named key for " + ip + ".");
  const data = { ip, user, ssh_port, password: field.value };
  field.value = "";
  try {
    let reply = await api("ssh/login", data);
    if (reply.fingerprint) {
      if (
        !confirm(
          [
            "Confirm SSH identity for " + ip + " on port " + (ssh_port || 22),
            reply.fingerprint,
            "Compare this fingerprint with the administrator or node console. Continue only if it matches.",
          ].join("\n\n"),
        )
      )
        throw Error("SSH login cancelled.");
      reply = await api("ssh/login", { ...data, fingerprint: reply.fingerprint });
    }
    if (!reply.session) throw Error("SSH host identity could not be confirmed.");
    sshSession = reply.session;
  } catch (e) {
    throw Error(ip + " · " + e.message);
  } finally {
    data.password = "";
  }
}
async function loginNodes(connection) {
  if (mode === "managed") {
    for (const row of $("nodes").children) {
      const read = (k) => row.querySelector('[data-f="' + k + '"]').value.trim();
      await signIn(
        row.querySelector("[type=password]"),
        read("ip"),
        read("user"),
        read("ssh_port"),
        read("ssh_key"),
      );
    }
  } else if (connection.ssh_user) {
    for (const row of $("ipRows").children) {
      const ip = row.querySelector(".address").value.trim();
      if (connection.ips.includes(ip))
        await signIn(
          row.querySelector("[type=password]"),
          ip,
          connection.ssh_users[ip] || connection.ssh_user,
          connection.ssh_port,
          connection.ssh_key,
        );
    }
  }
}
function row(node) {
  const tr = document.createElement("tr");
  for (const [k, s] of Object.entries(schema.node)) {
    const el = input(s, null, node[k]);
    el.dataset.f = k;
    if (k === "ssh_port") el.placeholder = "Default";
    if (k === "ssh_key") {
      el.placeholder = "Default";
      el.maxLength = 63;
      el.autocomplete = "off";
    }
    const cell = tr.insertCell();
    cell.append(el);
    if (k === "user") cell.append(passwordField("SSH password"));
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
function numberRows() {
  const rows = [...$("ipRows").children];
  $("ipCount").textContent = rows.length;
  rows.forEach((row, i) => {
    const name = "Node " + (i + 1);
    row.querySelector("span").textContent = name;
    row.querySelector("input").setAttribute("aria-label", name + " IPv4 address");
    row.querySelector(".login").setAttribute("aria-label", name + " SSH / sudo username");
    row.querySelector("[type=password]").setAttribute("aria-label", name + " SSH password");
    row.querySelector("button").setAttribute("aria-label", "Remove " + name);
  });
}
function ipRow(address = "", login = "") {
  const line = document.createElement("div");
  line.className = "endpoint";
  line.innerHTML =
    '<span></span><input type="text" inputmode="decimal" spellcheck="false" class="address" placeholder="IPv4 address" /><button class="red" title="Remove node">×</button><label>SSH / sudo username<input class="login" type="text" autocomplete="off" placeholder="Shared login" /></label><label>SSH password</label><button class="single">Check node</button>';
  const input = line.querySelector(".address");
  input.value = address;
  line.querySelector(".login").value = login;
  line.querySelector(".login").placeholder = $("sshUser").value.trim() || "Linux user";
  line.querySelectorAll("label")[1].append(passwordField("Blank for SSH key"));
  line.querySelector(".single").onclick = async () => {
    message();
    $("sshEnabled").checked = true;
    ipHints();
    controls();
    try {
      const data = connectionForm(line);
      await provision("check", data);
      $("nodeSetup").scrollIntoView({ block: "start" });
    } catch (error) {
      message(error.message);
    }
  };
  line.querySelector("button").onclick = () => {
    line.remove();
    numberRows();
    changed();
  };
  $("ipRows").append(line);
  numberRows();
  return input;
}
function ipInputs() {
  return [...$("ipRows").querySelectorAll(".address")];
}
function appendIps() {
  const list = $("ips")
    .value.trim()
    .split(/[,;\s]+/)
    .filter(Boolean);
  if (!list.length) throw Error("Enter at least one node IPv4 address.");
  const seen = new Set(ipInputs().map((x) => x.value.trim()));
  for (const ip of list) {
    if (seen.has(ip)) throw Error("Duplicate IP address · " + ip);
    seen.add(ip);
  }
  const blanks = ipInputs().filter((el) => !el.value.trim());
  for (const ip of list) (blanks.shift() || ipRow()).value = ip;
  $("ips").value = "";
  $("ipBulk").open = false;
  changed();
}
function ipHints() {
  const ssh = $("sshEnabled").checked;
  $("sshLogin").hidden = !ssh;
  $("ipRows")
    .querySelectorAll(".login")
    .forEach((el) => (el.placeholder = (ssh && $("sshUser").value.trim()) || "Linux user"));
  $("sshOptions").hidden = !ssh;
  $("keyLabel").hidden = $("auth").value !== "key";
  $("sshInfo").textContent = ssh
    ? "Use each node’s Linux account or the shared username. Enter an SSH password or leave it blank for key access. Passwords are never saved."
    : schema.protocol + " alone provides throughput, latency, and error counts.";
}
function setupIP() {
  $("portName").textContent = schema.protocol + " port";
  $("ipHint").textContent = "Adding a node registers an existing member for measurement. " + schema.hint;
  $("ipRows").replaceChildren();
  $("ips").value = "";
  $("ipBulk").open = false;
  if (cfg.nodes.length)
    cfg.nodes.forEach((n) => ipRow(n.ip, n.user === cfg.cluster.ssh_user ? "" : n.user));
  else ipRow();
  $("cqlPort").value = cfg.cluster.port;
  $("sshEnabled").checked = !!cfg.cluster.ssh_user;
  $("sshUser").value = cfg.cluster.ssh_user || "";
  $("sshPort").value = cfg.cluster.ssh_port || "";
  $("keyName").value = cfg.cluster.ssh_key || "";
  $("auth").value = cfg.cluster.ssh_key ? "key" : "default";
  $("sshOptions").open = !!(cfg.cluster.ssh_key || cfg.cluster.ssh_port);
  ipHints();
  dirty = false;
  const known = cfg.nodes[0]?.known_nodes;
  $("connected").innerHTML = cfg.nodes.length
    ? "<hr><h2>" +
      esc(cfg.cluster.name) +
      "</h2>" +
      table(
        ["Node IP", "Port", ...Object.values(schema.identity_fields), "Host metrics"],
        cfg.nodes.map((n) => [
          n.ip,
          n.port,
          ...Object.keys(schema.identity_fields).map((k) => n[k]),
          n.user ? "SSH · " + n.user : "Off",
        ]),
      ) +
      (known > cfg.nodes.length
        ? '<p class="warn">The database reports ' +
          known +
          " nodes. The driver may contact other cluster members. Enter all node IPs to collect metrics from every host.</p>"
        : "")
    : "";
  controls();
}
function connectionForm(single) {
  if (!single && $("ips").value.trim()) appendIps();
  const rows = single ? [single] : [...$("ipRows").children];
  const ips = rows.map((row) => row.querySelector(".address").value.trim());
  if (
    new Set(ips).size !== ips.length ||
    (single && ipInputs().filter((el) => el.value.trim() === ips[0]).length > 1)
  )
    throw Error("Each IP address must appear only once.");
  if (!ips.length || ips.includes(""))
    throw Error("Enter an IPv4 address for each node or remove empty rows.");
  const ssh = $("sshEnabled").checked;
  const logins = rows.map((row) => row.querySelector(".login").value.trim());
  const shared = $("sshUser").value.trim();
  if (ssh && !shared && logins.some((user) => !user))
    throw Error("Enter an SSH username for each node or supply a shared username.");
  const named = ssh && $("auth").value === "key";
  if (named && !/^id_[A-Za-z0-9_-]{1,60}$/.test($("keyName").value.trim()))
    throw Error("Enter a key filename such as id_ed25519.");
  return {
    ssh_port: ssh ? $("sshPort").value : "",
    ssh_key: named ? $("keyName").value.trim() : "",
    ips,
    port: $("cqlPort").value,
    ssh_user: ssh ? shared || logins[0] : "",
    ssh_users: ssh
      ? Object.fromEntries(logins.map((login, i) => [ips[i], login]).filter(([, login]) => login))
      : {},
  };
}
async function connect() {
  const connection = connectionForm();
  if (connection.ssh_user) {
    const checked = await provision("check", connection);
    if (
      checked.rows.some(
        (row) =>
          row.status !== "Available" &&
          !(row.status === "Missing packages" && row.python && row.iproute2),
      )
    ) {
      $("nodeSetup").scrollIntoView({ block: "center" });
      throw Error("Review SSH monitoring setup for the listed nodes, then connect again.");
    }
  }
  connecting = true;
  controls();
  try {
    const reply = await api("connect", connection);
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
  clearReview();
  document.querySelectorAll("input[type=password]").forEach((el) => (el.value = ""));
  const ip = mode === "ip";
  $("modeIp").setAttribute("aria-pressed", String(ip));
  $("modeManaged").setAttribute("aria-pressed", String(!ip));
  $("infraTitle").textContent = schema.label + " · Infrastructure";
  $("modeIp").hidden = !catalog.ip_engines[engine];
  $("modeManaged").hidden = !catalog.engines[engine];
  $("managedPanel").hidden = $("manageActions").hidden = ip;
  $("ipPanel").hidden = !ip;
  $("subtitle").textContent = ip
    ? "Connect to an existing " + schema.label + " cluster over " + schema.protocol + "."
    : "Manage " + schema.label + " containers on dedicated hosts over SSH.";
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
const operations = {
  read: "Read",
  update: "Update",
  insert: "Insert",
  scan: "Scan",
  readmodifywrite: "Read-modify-write",
};
const opKeys = Object.keys(operations);
const opColors = ["var(--teal)", "var(--blue)", "var(--warn)", "var(--red)", "var(--violet)"];

function customData() {
  const mix = Object.fromEntries(opKeys.map((k) => [k, value($("mix_" + k))]));
  return { mix, ...(Number(mix.scan) > 0 ? { maxscanlength: value($("maxscanlength")) } : {}) };
}
function workloadInfo(changed = false) {
  const name = $("workload").value;
  const custom = name === "custom";
  if (changed)
    $("distribution").value = custom
      ? $("mixFields").dataset.distribution || "uniform"
      : name === "D"
        ? "latest"
        : "zipfian";
  $("customPanel").hidden = !custom;
  const { mix } = customData();
  const total = opKeys.reduce((n, k) => n + Math.round(Number(mix[k]) * 100), 0) / 100;
  const valid = total === 100 && opKeys.every((k) => mix[k] !== "" && $("mix_" + k).checkValidity());
  $("mixTotal").textContent = fmt(total, 2) + "% / 100%";
  $("mixTotal").className = valid ? "ok" : "warn";
  $("saveMix").disabled = !valid || (Number(mix.scan) > 0 && !$("maxscanlength").checkValidity());
  $("maxscanlength").parentElement.hidden = Number(mix.scan) === 0;
  let help = custom
    ? "Set the five operation percentages to a total of 100%."
    : name === "F"
      ? "RMW reads a record and updates it in one logical operation."
      : name === "D"
        ? "Latest favors recently inserted records."
        : name === "E"
          ? "Short scans use a uniform length of 1–100 records."
          : "";
  if (["D", "E"].includes(name) || (custom && Number(mix.insert) > 0))
    help += " Inserts can grow the dataset during the run. Allow extra disk space.";
  if (!custom && $("distribution").value !== (name === "D" ? "latest" : "zipfian"))
    help += " This key distribution overrides the YCSB preset.";
  $("workloadHint").textContent = help;
  $("workloadHint").hidden = !help;
}
function prepareMix() {
  let saved;
  try {
    saved = JSON.parse(localStorage.getItem("dbmetron.customMix"));
  } catch {}
  const fields = $("mixFields");
  fields.replaceChildren();
  fields.dataset.distribution = saved?.distribution || "uniform";
  for (const key of opKeys) {
    const e = field("mixFields", "mix_" + key, {
      label: operations[key] + " (%)",
      type: "number",
      min: 0,
      max: 100,
      default: saved?.mix?.[key] ?? 20,
    });
    e.step = 0.01;
    e.required = true;
  }
  field("mixFields", "maxscanlength", {
    label: "Maximum records per scan",
    type: "number",
    min: 1,
    max: 10000,
    default: saved?.maxscanlength ?? 100,
  }).required = true;
  $("saveMix").onclick = () => {
    try {
      fields.dataset.distribution = $("distribution").value;
      localStorage.setItem(
        "dbmetron.customMix",
        JSON.stringify({ ...customData(), distribution: fields.dataset.distribution }),
      );
      $("mixNotice").textContent =
        "Saved. Choose Custom again after reopening the dashboard to reuse this mix.";
    } catch {
      $("mixNotice").textContent = "Browser storage unavailable. You can still run the mix.";
    }
  };
  workloadInfo();
}
function mixDescription(t) {
  if (t.workload !== "custom" || !t.mix) return "YCSB " + t.workload;
  return (
    "Custom · " +
    opKeys.map((k) => operations[k] + " " + t.mix[k] + "%").join(" / ") +
    (t.maxscanlength ? " · scan limit " + t.maxscanlength : "")
  );
}
function prepareForm() {
  const t = schema.test;
  $("threadFields")
    .querySelectorAll("label:not(:first-child)")
    .forEach((el) => el.remove());
  $("threadPanel").hidden = engine !== "cassandra";
  $("threadMode").value = "automatic";
  delete $("savedTune").dataset.run;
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
  $("startPolicy").hidden = engine !== "cassandra";
  $("strictResearch").checked = false;
  $("loadRecovery").checked = false;
  reliabilityControls();
  $("coldStart").checked = false;
  $("coldPasswords").replaceChildren();
  $("coldDetail").hidden = true;
  if (engine === "cassandra") {
    showCalibrationSize();
    $("reload").checked = true;
    $("reload").parentElement.hidden = true;
    for (const id of ["load_threads", "threads"]) {
      const field = $(id);
      field.required = true;
      $("threadFields").append(field.parentElement);
    }
    threadControls();
  }
  prepareMix();
  executionControls();
  targets();
  formReady = true;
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
function reliabilityControls() {
  const strict = $("strictResearch").checked;
  if (strict) $("loadRecovery").checked = false;
  $("loadRecovery").disabled = strict;
  $("recoveryInfo").textContent = strict
    ? "Locked by Strict Research Mode. Failed attempts stop the series."
    : "On eligible insert failures, preserve the attempt, remove its incomplete benchmark data and reload from scratch with half as many Load threads. Up to two retries. Benchmark threads stay fixed.";
  const enabled = $("sustainable").checked;
  $("stabilitySeconds").disabled = !enabled;
  $("stabilityPanel").hidden = $("stabilityInfo").hidden = !enabled;
}
function threadControls() {
  const manual = $("threadMode").value === "manual";
  $("calibrationPanel").hidden = engine !== "cassandra" || manual;
  $("threadHint").textContent = manual
    ? "Run with these counts, without calibration. Each value accepts 1–4,096 threads."
    : "These are fallback counts. If calibration times out before a phase produces a valid sample, that phase uses the value shown here.";
}
function useCounts(pair) {
  $("load_threads").value = pair.load_threads;
  $("threads").value = pair.threads;
  $("threadMode").value = "manual";
  threadControls();
  preview();
}
function test() {
  const fields = {
    profile: cfg.profile,
    thread_mode: $("threadMode").value,
    strict_research: $("strictResearch").checked,
    load_recovery: $("loadRecovery").checked && !$("strictResearch").checked,
    ...executionData(),
    ...($("workload").value === "custom" ? customData() : {}),
    ...Object.fromEntries([...Object.keys(schema.test), "node"].map((k) => [k, value($(k))])),
  };
  if (fields.execution_mode === "sweep") fields.target = fields.sweep_rates[0];
  if (fields.dataset_sizes) fields.gb = fields.dataset_sizes[0];
  if (fields.dataset_passes != null) {
    fields.warmup = 0;
    fields.before = schema.test.before.default;
  }
  if (fields.execution_mode === "operations") fields.before = schema.test.before.default;
  return fields;
}
async function preview() {
  const current = ++planId;
  renderSummary();
  $("est").classList.remove("problem");
  if (dirty) {
    $("est").classList.add("problem");
    $("est").textContent = "Save your changes in Infrastructure first.";
    return;
  }
  const data = test();
  try {
    const p = await api("plan", data);
    if (current !== planId) return;
    $("est").textContent =
      (data.dataset_sizes ? "Largest size · " : "") +
      p.estimate +
      " " +
      (p.reset
        ? (data.thread_mode === "manual"
            ? "Manual run · " +
              data.load_threads +
              " load threads · " +
              data.threads +
              " benchmark threads. "
            : "A fresh load follows automatic calibration. ") +
          p.reset.keyspaces.length +
          " recorded benchmark keyspace(s) to remove. All other data in Cassandra is listed and removed too when you run."
        : p.load
          ? mode === "ip"
            ? "DBMetron will create a separate " +
              schema.namespace_label +
              " named dbmetron_… and keep existing data."
            : schema.load_warning + " when loading fresh data."
          : "DBMetron will reuse the existing dataset.") +
      (Number(data.target)
        ? " Latency is measured from the scheduled start time."
        : " Latency is measured from the actual start time.");
  } catch (e) {
    if (current !== planId) return;
    $("est").classList.add("problem");
    $("est").textContent = e.message;
  }
}
function controls() {
  const n = $("nodes").children.length,
    active = job.state.active.length,
    saved = cfg.nodes.length > 0;
  const off = dirty || held() || !saved || provisioning;
  $("nodeCount").textContent = n;
  $("noNodes").hidden = n > 0;
  $("pending").textContent = dirty ? "Unsaved changes" : "";
  document
    .querySelectorAll(".edit,#nodes input,#cluster input,#cluster select")
    .forEach((x) => (x.disabled = held() || provisioning));
  for (const id of ["count", "wsel", "bulkIps", "bulkUser"]) $(id).disabled = held() || provisioning;
  $("experimentLock").disabled = held();
  profileControls();
  $("start").disabled = off;
  $("stop").disabled = off || !active || job.state.stopped;
  $("nst").disabled = dirty || !active || provisioning;
  $("chk").disabled = off;
  $("wipe").disabled = off;
  $("run").disabled = off || !active || job.state.stopped;
  $("cancel").disabled =
    !busy || job.cancelling || job.engine !== (mode === "ip" ? engine + ".ip" : engine);
  $("modeIp").disabled = $("modeManaged").disabled = held() || connecting;
  $("connect").disabled = held() || connecting;
  $("ipPanel")
    .querySelectorAll("button,input,textarea")
    .forEach((el) => (el.disabled = held() || connecting));
  $("toMonitor").hidden =
    dirty || !saved || !cfg.cluster.ssh_user || connecting || job.state.profile !== cfg.profile;
  $("expansion").hidden = mode !== "managed" || !schema.supports_join || !active || job.state.stopped;
  const candidates = cfg.nodes.filter((n) => !job.state.active.includes(n.name));
  const signature = JSON.stringify(candidates.map((n) => [n.name, n.ip]));
  if ($("candidate").dataset.options !== signature) {
    $("candidate").dataset.options = signature;
    $("candidate").innerHTML =
      candidates.map((n) => option(n.name, n.name + " · " + n.ip)).join("") ||
      option("", "No spare hosts");
  }
  $("join").disabled = $("candidate").disabled = off || !candidates.length;
  $("joinHint").textContent = dirty
    ? "Save your changes first."
    : candidates.length
      ? "Use a dedicated host with an empty data directory."
      : "Add a node to the list and save to enable Join cluster.";
  const canRecord =
    saved &&
    !dirty &&
    !connecting &&
    (mode === "managed" || (cfg.cluster.ssh_user && cfg.profile === job.state.profile));
  $("record").disabled = $("duration").disabled = held() || !canRecord;
  $("recordInfo").textContent = held()
    ? "One job can run at a time."
    : canRecord
      ? "Sample CPU, RAM and network traffic on all " +
        cfg.nodes.length +
        " saved hosts every " +
        catalog.interval +
        " s without running YCSB. Results include a CSV download."
      : mode === "ip"
        ? "Enable SSH monitoring in Infrastructure and select Check and connect."
        : "Add and save the hosts in Infrastructure.";
  $("cancel").textContent = job.cancelling
    ? "Stopping…"
    : busy && job.kind === "recording"
      ? "Stop recording"
      : "Cancel job";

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
  threadControls();
  $("useSavedThreads").disabled = held() || dirty || provisioning;
  $("calibrate").disabled = $("run").disabled || provisioning;
  $("engine").disabled = held() || connecting || provisioning;
  document
    .querySelectorAll(".nodeButtons button")
    .forEach((el) => (el.disabled = held() || provisioning || connecting));
  $("nodeSetup").hidden = mode === "ip" && !$("sshEnabled").checked && !sshSession;
  $("disconnectSSH").hidden = !sshSession;
  $("disconnectSSH").disabled = held() || provisioning || connecting;
  $("nodeHelp").textContent =
    mode === "managed"
      ? dirty || !saved
        ? "Save your hosts before checking them."
        : "Blank SSH port and key fields use OpenSSH defaults. Named keys must be filenames such as id_ed25519 in ~/.ssh."
      : "Check monitoring before saving a connection. Confirm new SSH fingerprints with the node administrator.";
  for (const el of [$("cleanHosts"), ...document.querySelectorAll(".cleanData")])
    el.disabled = !cleanable();
  $("inspectHosts").disabled = $("verifyHosts").disabled =
    held() || connecting || provisioning || (mode === "managed" && (dirty || !saved));
  $("packageList")
    .querySelectorAll("input")
    .forEach((el) => (el.disabled = held() || connecting || provisioning));
  selection();
  if (provisioning) {
    for (const id of ["modeIp", "modeManaged", "record", "run", "connect"]) $(id).disabled = true;
    $("ipPanel")
      .querySelectorAll("button,input,textarea,select")
      .forEach((el) => (el.disabled = true));
  } else $("auth").disabled = held() || connecting;
  renderSummary();
  renderLock();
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
  // Lock before the request so that a second click cannot change the submitted settings.
  starting = true;
  controls();
  try {
    await api(url, params);
    location.hash = "monitor";
    await tick();
  } finally {
    starting = false;
    controls();
  }
}
function clearReview() {
  review = null;
  $("healthRows").replaceChildren();
  $("packageList").replaceChildren();
  $("review").hidden = true;
  $("healthSummary").textContent = "";
}
function selection() {
  const picked = [...$("packageList").querySelectorAll("input:checked")].map((el) => el.value);
  $("chosen").textContent = picked.length + " selected";
  $("installHosts").disabled = !review?.token || !picked.length || busy || connecting || provisioning;
  return picked;
}
function showReview(result) {
  review = result;
  const rows = result.rows;
  const ready = rows.filter((r) => ["Verified", "Available"].includes(r.status)).length;
  const verified = rows.filter((r) => r.passed).length;
  $("healthSummary").textContent =
    ready + " / " + rows.length + " available · " + verified + " fully verified";
  $("healthRows").innerHTML = table(
    [
      "Host",
      "SSH",
      schema.label,
      "Actions",
      "Disk space",
      "Monitoring",
      "Runtime",
      "Live metrics",
      "Details",
    ],
    rows.map((r) => {
      const sample = r.sample;
      return [
        r.name === r.ip ? r.ip : r.name + " · " + r.ip,
        r.ssh ? "Connected" : "Failed",
        r.database,
        "",
        "",
        r.status === "Verified" && !r.passed ? "Host only" : r.status,
        r.ssh
          ? [
              r.os,
              r.python || "Python missing",
              r.iproute2 ? "iproute2" : "iproute2 missing",
              ...(r.kind ? [r.java ? "Java " + r.java : "Java unavailable"] : []),
            ].join(" · ")
          : "—",
        r.checks ? "" : "Awaiting verification",
        sample
          ? sample.interface +
            " · CPU " +
            fmt(sample.cpu_pct, 1) +
            "% · RAM " +
            fmt(sample.ram_pct, 1) +
            "% · RX " +
            fmt(sample.rx_mbps) +
            " / TX " +
            fmt(sample.tx_mbps) +
            " Mbit/s"
          : r.detail ||
            (r.missing.length ? r.missing.join(", ") : "Use Verify all metrics to test live readings."),
      ];
    }),
  );
  $("healthRows")
    .querySelectorAll("tbody tr")
    .forEach((tr, i) => {
      const cell = tr.cells[5];
      tr.cells[2].className = rows[i].database.startsWith("Running") ? "ok" : "warn";
      cell.className = ["Available", "Verified"].includes(rows[i].status) ? "ok" : "warn";
      tr.cells[6].className = tr.cells[8].className = "wraptext";
      diskSpace(tr.cells[4], rows[i]);
      const host = rows[i];
      if (host.checks) {
        const list = document.createElement("div");
        list.className = "metricChecks";
        for (const [name, ok] of Object.entries(host.checks)) {
          const item = document.createElement("span");
          item.className = ok ? "ok" : "warn";
          item.textContent = (ok ? "✓ " : "× ") + name;
          list.append(item);
        }
        tr.cells[7].append(list);
      }
      if (host.sample && host.detail) tr.cells[8].append(" · " + host.detail);
      if (host.version) tr.cells[2].append(" · " + host.version);
      if (host.kind === "docker" && (!host.java_ok || !host.coreutils))
        tr.cells[8].append(" · Check Docker access and Java 17+, base64 and mktemp in the container.");
      nodeButtons(tr, rows[i]);
    });
  $("review").hidden = !result.token;
  $("packageList").replaceChildren();
  for (const row of rows.filter((r) => r.installable)) {
    const label = document.createElement("label");
    label.className = "check";
    const box = document.createElement("input");
    box.type = "checkbox";
    box.value = row.ip;
    label.append(box, document.createTextNode(row.ip + " · " + row.missing.join(", ")));
    const group = document.createElement("div");
    const secret = passwordField("sudo password for " + row.ip);
    secret.placeholder = "sudo password (if required)";
    secret.hidden = true;
    box.onchange = () => {
      secret.hidden = !box.checked;
      if (!box.checked) secret.value = "";
    };
    group.append(label, secret);
    $("packageList").append(group);
  }
  selection();
}
async function provision(action, connection) {
  if (provisioning) throw Error("Setup is already running.");
  const params = {
    connection:
      action === "install" ? review?.connection : connection || (mode === "ip" ? connectionForm() : {}),
  };
  if (action === "install") {
    const selected = selection();
    if (!review?.token || !selected.length)
      throw Error("Check monitoring and select eligible hosts first.");
    const lines = review.rows
      .filter((r) => selected.includes(r.ip))
      .map((r) => r.ip + " · " + r.missing.join(", "));
    if (
      !confirm(
        [
          "Refresh APT metadata and install these monitoring packages and required dependencies using sudo?",
          "",
          ...lines,
          "",
          "This changes the selected Ubuntu hosts.",
        ].join("\n"),
      )
    )
      return;
    const sudo_passwords = {};
    for (const box of $("packageList").querySelectorAll("input:checked")) {
      const secret = box.parentElement.nextElementSibling;
      if (secret.value) sudo_passwords[box.value] = secret.value;
      secret.value = "";
    }
    Object.assign(params, { selected, token: review.token, confirm: true, sudo_passwords });
  }
  clearReview();
  provisioning = true;
  controls();
  $("nodeSetup").setAttribute("aria-busy", "true");
  $("healthSummary").textContent = {
    check: "Checking SSH access and packages…",
    verify: "Sampling Linux, Cassandra and JVM counters…",
    install: "Installing and verifying selected hosts…",
  }[action];
  try {
    if (action !== "install") await loginNodes(params.connection);
    const result = await api("provision/" + action, params);
    result.connection = params.connection;
    showReview(result);
    if (action === "install") {
      const done = result.rows.filter(
        (r) => params.selected.includes(r.ip) && r.status === "Verified",
      ).length;
      message(
        done +
          " of " +
          params.selected.length +
          " selected hosts verified. " +
          (done === params.selected.length
            ? mode === "ip"
              ? "Select Check and connect to save your profile."
              : "You can now record metrics."
            : "Review the host details and check again."),
        done !== params.selected.length,
      );
    }
    return result;
  } catch (error) {
    $("healthSummary").textContent = error.message;
    throw error;
  } finally {
    delete params.sudo_passwords;
    provisioning = false;
    $("nodeSetup").setAttribute("aria-busy", "false");
    controls();
  }
}
function cleanable() {
  return (
    engine === "cassandra" &&
    !dirty &&
    !held() &&
    !connecting &&
    !provisioning &&
    job.state.active.length > 0 &&
    !job.state.stopped
  );
}
function diskSpace(cell, row) {
  cell.replaceChildren();
  if (!row.disk_total_bytes) {
    cell.textContent = "—";
    return;
  }
  const free = row.disk_free_bytes,
    total = row.disk_total_bytes,
    share = (100 * free) / total;
  const main = document.createElement("strong"),
    note = document.createElement("small");
  main.textContent = fmt(free / 1e9, 1) + " GB free";
  note.textContent = "of " + fmt(total / 1e9, 1) + " GB total · " + fmt(share, 0) + "% free";
  cell.className = "diskSpace" + (share < 15 ? " warn" : "");
  cell.title =
    row.disk_path === "/"
      ? "System disk. The Cassandra data directory was not found."
      : "Cassandra data · " + row.disk_path;
  const source = document.createElement("small");
  source.textContent = [
    { live: "Live", paused: "Paused during measurement", failed: "No reading since" }[row.disk_state],
    row.checked_at && new Date(row.checked_at * 1000).toLocaleTimeString(),
    row.hostname,
  ]
    .filter(Boolean)
    .join(" · ");
  source.className = row.disk_state || "";
  cell.append(main, note, source);
}
let diskReadAt = 0;
let diskReading = false;
async function liveDisk() {
  const result = review;
  if (
    diskReading ||
    provisioning ||
    document.hidden ||
    !result?.rows.some((r) => r.disk_total_bytes) ||
    !$("healthRows").offsetParent ||
    $("nodeDialog").open ||
    // A running job gets fewer readings, so that they do not affect it.
    performance.now() - diskReadAt < (busy ? 30000 : 5000)
  )
    return;
  diskReading = true;
  diskReadAt = performance.now();
  try {
    const found = await api("disk", {});
    if (review !== result || provisioning) return;
    const fresh = new Map(found.rows.map((r) => [r.ip, r]));
    const lines = $("healthRows").querySelectorAll("tbody tr");
    result.rows.forEach((row, i) => {
      const { failed, ...values } = fresh.get(row.ip) || {};
      if (!row.disk_total_bytes || (!found.paused && !values.ip)) return;
      Object.assign(row, values, { disk_state: found.paused ? "paused" : failed ? "failed" : "live" });
      diskSpace(lines[i].cells[4], row);
    });
  } catch {
    // The status line already reports a lost controller. The last time stays visible here.
  } finally {
    diskReading = false;
  }
}
setInterval(liveDisk, 1000);
function nodeButtons(tr, row) {
  if (!row.node_token) return;
  const group = document.createElement("div");
  group.className = "nodeButtons";
  const toggle = document.createElement("button"),
    menu = document.createElement("div");
  toggle.type = "button";
  toggle.className = "dots";
  toggle.textContent = "⋮";
  toggle.title = "Actions";
  toggle.disabled = busy || provisioning;
  toggle.setAttribute("aria-label", "Actions · " + row.ip);
  toggle.setAttribute("aria-haspopup", "menu");
  toggle.setAttribute("aria-expanded", "false");
  menu.className = "nodeMenu";
  menu.setAttribute("role", "menu");
  menu.setAttribute("aria-label", "Actions · " + row.ip);
  // A popover is not clipped by the scrolling table and closes on Escape or an outside click.
  menu.popover = "auto";
  toggle.popoverTargetElement = menu;
  const hide = () => menu.hidePopover();
  menu.addEventListener("toggle", (e) => {
    const open = e.newState === "open";
    toggle.setAttribute("aria-expanded", String(open));
    window[open ? "addEventListener" : "removeEventListener"]("scroll", hide, true);
    window[open ? "addEventListener" : "removeEventListener"]("resize", hide);
    if (!open) return;
    const at = toggle.getBoundingClientRect(),
      below = at.bottom + 4 + menu.offsetHeight <= innerHeight;
    menu.style.left = Math.max(8, Math.min(at.left, innerWidth - menu.offsetWidth - 8)) + "px";
    menu.style.top = Math.max(8, below ? at.bottom + 4 : at.top - 4 - menu.offsetHeight) + "px";
    menu.querySelector("button:not(:disabled)")?.focus({ preventScroll: true });
  });
  menu.onkeydown = (e) => {
    const items = [...menu.querySelectorAll("button:not(:disabled)")],
      now = items.indexOf(document.activeElement);
    const next = { ArrowDown: now + 1, ArrowUp: now - 1, Home: 0, End: items.length - 1 }[e.key];
    if (next === undefined || !items.length) return;
    e.preventDefault();
    items[(next + items.length) % items.length].focus();
  };
  group.append(toggle, menu);
  function button(text, action, style = "") {
    const b = document.createElement("button");
    b.textContent = text;
    b.className = style;
    b.disabled = busy || provisioning;
    b.type = "button";
    b.setAttribute("role", "menuitem");
    b.onclick = () => {
      menu.hidePopover();
      openNode(row, action);
    };
    menu.append(b);
  }
  if (row.database === "Not detected" && mode === "ip")
    button("Install Cassandra", "install", "primary");
  button("Info", "info");
  if (row.kind) {
    button("Settings", "settings");
    button("JVM heap", "heap_read");
    button("Configure JMX", "jmx_plan");
    button("Restore configuration", "jmx_restore");
    if (!row.passed) button("Fix all", "fix");

    button("Free up space", "space");
    button("Restart", "restart", "red");
  }
  // Cleaning uses CQL, so it does not depend on how Cassandra was detected over SSH.
  if (engine === "cassandra") button("Clean data", "clean", "red cleanData");
  tr.cells[3].append(group);
}
function spaceWarning(space) {
  if (!space) return [];
  const gb = (bytes) => fmt(bytes / 1e9, 1) + " GB";
  const line = (r) =>
    r.name +
    " · " +
    (r.available == null
      ? "free space unknown"
      : gb(r.available) +
        " available after cleaning" +
        (r.reclaim ? " (" + gb(r.free) + " free now)" : ""));
  const lines = (status) => space.nodes.filter((r) => r.status === status).map(line);
  const low = lines("Low"),
    watch = lines("Watch"),
    unknown = lines("Unknown");
  const need = space.gb + " GB with replicas and compaction needs about ";
  const result = [];
  if (low.length)
    result.push(
      "⚠ NOT ENOUGH DISK SPACE · " +
        need +
        gb(space.required) +
        " per node. The run will probably stop before Load, after your data is deleted.\n" +
        low.join("\n") +
        (space.fits_gb ? "\nLargest dataset that fits: " + space.fits_gb + " GB." : ""),
    );
  if (watch.length)
    result.push(
      "⚠ Calibration may run out of space · All trial tables together could need " +
        gb(space.peak) +
        " per node.\n" +
        watch.join("\n"),
    );
  if (unknown.length)
    result.push(
      need + gb(space.required) + " per node. Check the space yourself.\n" + unknown.join("\n"),
    );
  if (!result.length)
    result.push(
      "Disk space is sufficient · " +
        need +
        gb(space.required) +
        " per node.\n" +
        lines("OK").join("\n"),
    );
  return result;
}
function usageReport(disks, size) {
  if (!disks?.length) return "";
  return (
    "<h3>What takes up space</h3>" +
    disks
      .map(
        (d) =>
          "<p>" +
          esc(d.mount) +
          " · " +
          size(d.used) +
          " used · " +
          size(d.free) +
          " free of " +
          size(d.total) +
          "</p>" +
          (d.rows
            ? '<div class="spaceUsage">' +
              table(
                ["Size", "Location", "Contents"],
                d.rows.map((r) => [
                  size(r.bytes),
                  r.path ? r.path + (r.rest ? " (other files)" : "") : "—",
                  r.what,
                ]),
              ) +
              "</div>"
            : '<p class="warn">The check took too long. Try again when the node is idle.</p>'),
      )
      .join("") +
    '<p class="mut">This list is for information. DBMetron does not delete these locations.</p>'
  );
}
function keyspaceLabel(name) {
  const own =
    /^dbmetron_(tune_[a-f0-9]{20}|[a-f0-9]{16})$/.test(name) || (mode === "managed" && name === "ycsb");
  return own ? name : name + " (not created by DBMetron)";
}
function openNode(row, action) {
  if (provisioning || busy) return;
  const dialog = $("nodeDialog"),
    content = $("nodeContent"),
    status = $("nodeMessage"),
    submit = $("nodeSubmit"),
    close = $("nodeClose"),
    sudo = $("nodeSudo"),
    cancel = $("nodeCancel");
  const kindName = row.kind === "docker" ? "Docker container" : "Ubuntu service";
  let working = false;
  const title = {
    heap_read: "JVM heap",
    jmx_plan: "Configure JMX",
    jmx_restore: "Restore configuration · JMX",
    fix: "Fix all · Monitoring",
    info: "Node information",
    settings: "Cassandra settings",
    install: "Install Cassandra",
    restart: "Restart Cassandra",
    clean: "Clean all data · All nodes",
    space: "Free up space · This node",
  }[action];
  $("nodeTitle").textContent = title;
  $("nodeAddress").textContent = (row.hostname ? row.hostname + " · " : "") + row.ip;
  content.replaceChildren();
  status.textContent = "";
  status.className = "mut";
  sudo.value = "";
  sudo.parentElement.hidden = true;
  submit.hidden = true;
  submit.className = "primary";
  submit.onclick = null;
  close.onclick = cancel.onclick = () => dialog.close();
  cancel.textContent = "Close";
  dialog.oncancel = (e) => {
    if (working) e.preventDefault();
  };
  dialog.classList.toggle("wide", action === "space");
  dialog.classList.remove("advanced");
  dialog.onclose = () => {
    if (dialog.open) return;
    submit.onclick = null;
    dialog.classList.remove("advanced");
    sudo.value = "";
    content.replaceChildren();
  };
  function show(text, error = false) {
    status.className = error ? "warn" : "mut";
    status.textContent = text;
  }
  function lock(state) {
    working = state;
    dialog.setAttribute("aria-busy", String(state));
    provisioning = state;
    for (const el of dialog.querySelectorAll("button,input,select,textarea")) el.disabled = state;
    controls();
  }
  function request(operation, extra = {}) {
    const body = { ip: row.ip, node_token: row.node_token, ...extra };
    if (sudo.value && !sudo.parentElement.hidden) body.sudo_password = sudo.value;
    sudo.value = "";
    return api("node/" + operation, body);
  }
  function primary(text, fn) {
    submit.hidden = false;
    submit.textContent = text;
    submit.onclick = fn;
    cancel.textContent = "Cancel";
  }
  async function change(operation, params, summary) {
    const editing = [
      "save",
      "apply",
      "restore",
      "jmx_apply",
      "jmx_restore",
      "heap_apply",
      "heap_restore",
    ].includes(operation);
    if (working || !confirm([summary, "Target · " + row.ip, "Continue?"].join("\n\n"))) return;
    lock(true);
    show(
      editing
        ? "Backing up and saving the configuration…"
        : "Waiting for Cassandra. Keep this window open. This may take several minutes.",
    );
    let retry = false;
    try {
      const result = await request(operation, { ...params, confirm: true });
      if (review) {
        review.rows = review.rows.map((item) => (item.ip === row.ip ? result.row : item));
        review.token = null;
        showReview(review);
      }
      content.replaceChildren();
      $("nodeTitle").textContent = editing
        ? "Settings saved"
        : operation === "restart"
          ? "Restart requested"
          : "Installation completed";
      if (editing) {
        show(
          "Backup on " +
            result.target +
            " · " +
            result.backup +
            ". Restart Cassandra to apply the new values.",
        );
        if (result.row.node_token && result.row.kind)
          primary("Restart Cassandra", () => {
            dialog.close();
            setTimeout(() => openNode(result.row, "restart"), 0);
          });
        else submit.hidden = true;
      } else {
        submit.hidden = true;
        show(
          result.ready
            ? "Cassandra reports that CQL is running on " +
                result.target +
                ". Use Check and connect to verify access from the controller."
            : "CQL readiness was not confirmed. Inspect the service or container logs and check the node again.",
          !result.ready,
        );
      }
    } catch (e) {
      if (operation === "apply" && /YAML|heap|cluster_name|port from/.test(e.message)) {
        retry = true;
        show(e.message, true);
      } else {
        submit.hidden = true;
        show(e.message + " Run Check monitoring before retrying.", true);
      }
    } finally {
      if (!retry) sudo.parentElement.hidden = true;
      cancel.textContent = "Close";
      lock(false);
    }
  }
  async function advanced(elevated = false) {
    if (working) return;
    if (
      !elevated &&
      !confirm(
        "Open the full configuration for " +
          row.ip +
          "? It may contain credentials. Only continue in a private browser session.",
      )
    )
      return;
    lock(true);
    show("Reading cassandra.yaml and jvm-server.options…");
    try {
      const data = await request("config", { kind: row.kind, elevated });
      dialog.classList.add("advanced");
      content.innerHTML =
        '<div class="section-title"><h3>cassandra.yaml</h3><span id="lineCount"></span></div><p class="mut">This file may contain secrets. Review changes carefully. Invalid service settings can prevent startup.</p><textarea id="fullYaml" wrap="off" spellcheck="false" autocomplete="off" autocapitalize="off" aria-label="Full cassandra.yaml"></textarea>' +
        '<h3>JVM heap</h3><label class="check"><input id="heapDefault" type="checkbox"/>Use the deployment defaults</label><div class="grid two" id="heapSizes"><label>Initial heap · Xms (MiB)<input type="number" id="heapInitial" required min="256" max="1048576"/></label><label>Maximum heap · Xmx (MiB)<input type="number" id="heapMaximum" required min="256" max="1048576"/></label></div>' +
        '<p class="mut">Leave room for off-heap memory and the operating system. Check the container memory limit before changing these values.</p>' +
        '<details class="backupPanel"><summary>Restore a backup</summary><p>Backups belong to this node. Earlier YAML-only backups keep the current heap. A restore backs up the current files first.</p><label>Backup on node<select id="backupList"></select></label><button class="red" id="restoreConfig">Restore selected backup</button></details>';
      const editor = $("fullYaml");
      editor.value = data.document;
      editor.oninput = () => {
        $("lineCount").textContent = fmt(editor.value.split("\n").length, 0) + " lines";
      };
      editor.oninput();
      $("heapDefault").checked = !Object.keys(data.heap).length;
      $("heapInitial").value = data.heap.initial ?? 1024;
      $("heapMaximum").value = data.heap.maximum ?? 1024;
      $("heapDefault").onchange = () => {
        $("heapSizes").hidden = $("heapDefault").checked;
      };
      $("heapDefault").onchange();
      $("backupList").innerHTML = data.backups.length
        ? data.backups
            .map((id) => option(id, new Date(Number(id) / 1e6).toLocaleString("en-GB") + " · " + id))
            .join("")
        : option("", "No backups yet");
      $("restoreConfig").hidden = !data.backups.length;
      $("restoreConfig").onclick = () =>
        change(
          "restore",
          { kind: row.kind, revision: data.revision, backup_id: $("backupList").value },
          "Restore " +
            $("backupList").selectedOptions[0].textContent +
            "? Unsaved edits in this window will be discarded.",
        );
      sudo.parentElement.hidden = row.kind === "docker" && !row.docker_root;
      primary("Save configuration", () => {
        const heap = $("heapDefault").checked
          ? {}
          : { initial: $("heapInitial").valueAsNumber, maximum: $("heapMaximum").valueAsNumber };
        if (!$("heapDefault").checked) {
          if (!$("heapInitial").reportValidity() || !$("heapMaximum").reportValidity()) return;
          if (heap.initial > heap.maximum) return show("Initial heap cannot exceed maximum heap.", true);
        }
        const documentText = editor.value;
        const changed = documentText !== data.document.replace(/\r\n/g, "\n");
        if (!changed && JSON.stringify(heap) === JSON.stringify(data.heap))
          return show("No configuration changes.", true);
        change(
          "apply",
          {
            kind: row.kind,
            revision: data.revision,
            document: changed ? documentText : data.document,
            heap,
          },
          "Back up and save " +
            (changed ? "the edited YAML and " : "") +
            "JVM heap settings? Restart separately to apply them.",
        );
      });
      show(
        "YAML structure is checked before saving. Cassandra validates deployment-specific options at startup. Docker may reset settings controlled by environment variables.",
      );
    } catch (e) {
      show(e.message, true);
      sudo.parentElement.hidden = false;
      primary("Read full configuration with sudo", () => advanced(true));
    } finally {
      lock(false);
    }
  }

  async function load(elevated = false) {
    lock(true);
    show(action === "info" ? "Reading hardware and software…" : "Reading cassandra.yaml…");
    try {
      if (action === "info") {
        const { row: r, hardware: h } = await request("info");
        const data = [
          ["Host", r.hostname || r.ip],
          ["IPv4 address", r.ip],
          ["Apache Cassandra", r.database + (r.version ? " · " + r.version : "")],
          ["Monitoring", r.status],
          ["Python", r.python || "Missing"],
          ["iproute2", r.iproute2 ? "Installed" : "Missing"],
        ];
        if (h) data.push(...hardwareRows(h));
        else data.push(["Operating system", r.os || "Unknown"]);
        content.innerHTML = table(["Component", "Observed value"], data);
        show(
          h
            ? "Live inventory from the selected host."
            : "Hardware inventory unavailable. Check Python 3 and SSH access.",
          !h,
        );
      } else {
        const result = await request("settings", { kind: row.kind, elevated });
        const fields = Object.entries(result.fields);
        content.innerHTML =
          '<p class="mut">' +
          esc(result.target) +
          ' · /etc/cassandra/cassandra.yaml</p><div class="grid two" id="settingsGrid"></div><p>Saving creates a backup on this node. Restart separately to apply the changes.</p>';
        for (const [key, [name, min, max, unit]] of fields) {
          const el = field(
            "settingsGrid",
            "tune_" + key,
            { label: name + (unit ? " (" + unit + ")" : ""), type: "number", min, max },
            result.values[key],
          );
          el.title = key + " · " + min + " – " + max;
        }
        show("");
        sudo.parentElement.hidden = row.kind === "docker" && !row.docker_root;
        primary("Save settings", () => {
          const changes = {},
            lines = [];
          for (const [key, [name, , , unit]] of fields) {
            const el = $("tune_" + key),
              value = el.valueAsNumber;
            if (value === result.values[key]) continue;
            if (!Number.isInteger(value) || !el.checkValidity()) {
              show("Check the value for " + name + ".", true);
              el.focus();
              return;
            }
            changes[key] = value;
            lines.push(name + " · " + result.values[key] + " → " + value + " " + unit);
          }
          if (!lines.length) return show("Change a setting before saving.", true);
          change(
            "save",
            { kind: row.kind, changes, revision: result.revision },
            "Save these changes and create a backup?\n" + lines.join("\n"),
          );
        });
      }
    } catch (e) {
      show(e.message, true);
      if (action === "settings") {
        sudo.parentElement.hidden = false;
        primary("Read with sudo", () => load(true));
      }
    } finally {
      if (action === "settings") {
        const full = document.createElement("button");
        full.id = "openConfig";
        full.textContent = "Full YAML, JVM heap & backups";
        full.onclick = () => advanced(false);
        content.querySelector("#openConfig")?.remove();
        content.prepend(full);
      }
      lock(false);
    }
  }
  dialog.showModal();
  async function reviewJmx(elevated = false) {
    lock(true);
    show("Checking the local JMX branch and available backups…");
    submit.hidden = true;
    try {
      const plan = await request("jmx_plan", { kind: row.kind, elevated });
      const restoring = action === "jmx_restore";
      const choice = document.createElement("select");
      choice.id = "jmxBackup";
      content.innerHTML =
        "<p>" + esc(kindName) + " · " + esc(plan.target) + "</p><p>" + esc(plan.message) + "</p>";
      if (plan.blocked) return show("Automatic changes are unavailable for this configuration.", true);
      if (restoring) {
        if (!plan.backups.length) return show("No JMX backups were found on this node.");
        for (const id of plan.backups)
          choice.add(new Option(new Date(Number(id) / 1e6).toLocaleString() + " · " + id, id));
        const label = document.createElement("label");
        label.textContent = "JMX configuration backup";
        label.append(choice);
        content.append(label);
      } else if (!plan.change) {
        show("No file changes required. The verification reads live counters via SSH.");
        return primary("Verify all metrics", async () => {
          dialog.close();
          try {
            await provision("verify", review.connection);
          } catch (e) {
            message(e.message, true);
          }
        });
      }
      const info = document.createElement("p");
      info.className = "mut";
      info.textContent =
        "A backup is saved on this node before writing. Authentication, TLS and firewall rules stay unchanged. Restart is a separate step.";
      content.append(info);
      sudo.parentElement.hidden = row.kind === "docker" && !row.docker_root;
      show("Review the change for this node only.");
      primary(restoring ? "Restore configuration" : "Configure JMX", () =>
        change(
          restoring ? "jmx_restore" : "jmx_apply",
          { kind: row.kind, revision: plan.revision, ...(restoring ? { backup_id: choice.value } : {}) },
          restoring
            ? "Back up the current JMX settings and restore backup " + choice.value + "?"
            : "Back up cassandra-env.sh and set the local JMX port to 7199?",
        ),
      );
    } catch (e) {
      show(e.message, true);
      sudo.parentElement.hidden = false;
      primary("Retry review with sudo", () => reviewJmx(true));
    } finally {
      lock(false);
    }
  }
  async function reviewSpace() {
    lock(true);
    show("Looking for files that are no longer needed…");
    submit.hidden = true;
    try {
      let elevated = true,
        found;
      try {
        found = await request("space_scan", { kind: row.kind, elevated });
      } catch (e) {
        // A Docker group member can check the container without sudo, but not the host.
        if (row.kind !== "docker" || row.docker_root) throw e;
        elevated = false;
        found = await request("space_scan", { kind: row.kind });
      }
      const items = found.items.filter((i) => i.files || i.folders);
      const size = (bytes) => (bytes >= 1e9 ? fmt(bytes / 1e9, 2) + " GB" : fmt(bytes / 1e6, 1) + " MB");
      content.innerHTML =
        "<p>Only this node is affected. Current keyspaces, settings, active logs and saved results stay. To delete the datasets themselves, use Clean data.</p>" +
        '<div id="spaceItems"></div>' +
        (found.items.some((i) => i.key === "data")
          ? ""
          : '<p class="warn">Cassandra does not answer, so old data files cannot be checked safely.</p>') +
        (row.disk_total_bytes
          ? '<p class="mut">Disk · ' +
            size(row.disk_free_bytes) +
            " free of " +
            size(row.disk_total_bytes) +
            "</p>"
          : "") +
        usageReport(found.usage, size);
      sudo.parentElement.hidden = false;
      if (!elevated) {
        show("Enter the sudo password to check the whole disk, not only the container.");
        if (!items.length) return primary("Check with sudo", reviewSpace);
        const again = document.createElement("button");
        again.type = "button";
        again.textContent = "Check whole disk";
        again.onclick = reviewSpace;
        content.append(again);
      } else if (!items.length) {
        sudo.parentElement.hidden = true;
        return show("Nothing to remove automatically on this node.");
      }
      const boxes = items.map((i) => {
        const label = document.createElement("label"),
          box = document.createElement("input");
        label.className = "check";
        box.type = "checkbox";
        box.value = i.key;
        box.checked = i.selected;
        label.append(
          box,
          i.label +
            " · " +
            size(i.bytes) +
            " · " +
            fmt(i.files, 0) +
            (i.files === 1 ? " file" : " files") +
            (i.host ? " · system" : ""),
        );
        $("spaceItems").append(label);
        return box;
      });
      const chosen = () => items.filter((_, i) => boxes[i].checked);
      const total = () => size(chosen().reduce((sum, i) => sum + i.bytes, 0));
      primary("", async () => {
        const picked = chosen();
        if (!picked.length) return show("Select what to remove.", true);
        const lines = picked.map((i) => i.label + " · " + size(i.bytes));
        if (
          !confirm(
            "Permanently remove from " +
              row.ip +
              "?\n\n" +
              lines.join("\n") +
              "\n\nThis cannot be undone.",
          )
        )
          return;
        lock(true);
        show("Removing files…");
        try {
          const result = await request("space_clean", {
            kind: row.kind,
            elevated,
            confirm: true,
            items: picked.map((i) => i.key),
          });
          review.rows = review.rows.map((r) => (r.ip === row.ip ? result.row : r));
          review.token = null;
          showReview(review);
          content.replaceChildren();
          const now = result.row;
          show(
            "Freed " +
              size(result.freed) +
              "." +
              (now.disk_total_bytes
                ? " " + size(now.disk_free_bytes) + " free of " + size(now.disk_total_bytes) + "."
                : "") +
              (result.remaining ? " " + size(result.remaining) + " could not be removed." : ""),
            result.remaining > 0,
          );
        } catch (e) {
          show(e.message + " Run Check monitoring before retrying.", true);
        } finally {
          submit.hidden = sudo.parentElement.hidden = true;
          cancel.textContent = "Close";
          lock(false);
        }
      });
      const update = () => (submit.textContent = "Free " + total());
      for (const box of boxes) box.onchange = update;
      update();
      submit.className = "red";
      if (elevated) show("Enter the sudo password again if this account needs one.");
    } catch (e) {
      show("Enter the sudo password of this node to read its data and log folders. " + e.message, true);
      sudo.parentElement.hidden = false;
      primary("Check with sudo", reviewSpace);
    } finally {
      lock(false);
    }
  }
  async function reviewClean() {
    $("nodeAddress").textContent = cfg.cluster.name || "";
    lock(true);
    show("Checking every node for data left by earlier tests…");
    try {
      if (mode === "ip" && (dirty || !cfg.profile)) throw Error("Select Check and connect first.");
      const found = await api("clean/review", { profile: cfg.profile });
      const names = found.reset.keyspaces;
      const old = found.nodes.some((n) => n.snapshots !== 0);
      content.innerHTML =
        "<p>This frees disk space on every node of the cluster. It removes all keyspaces and all snapshots, including data that DBMetron did not create. Cassandra system keyspaces, users and settings stay. Saved results stay on this controller.</p>" +
        "<h3>Keyspaces to remove</h3>" +
        (names.length
          ? '<ul class="cleanList">' +
            names.map((n) => "<li>" + esc(keyspaceLabel(n)) + "</li>").join("") +
            "</ul>"
          : "<p>None.</p>") +
        table(
          ["Node", "Snapshots"],
          found.nodes.map((n) => [
            n.ip,
            n.snapshots == null
              ? "Not reported by this Cassandra version"
              : n.snapshots
                ? fmt(n.snapshot_bytes / 1e6, 1) + " MB · " + n.snapshots + " keyspace(s)"
                : "None",
          ]),
        );
      if (!names.length && !old) return show("Every node is already clean.");
      if (old && !found.ssh)
        show("Snapshots can only be removed over SSH. Enable SSH monitoring and reconnect.", true);
      else show("This cannot be undone.");
      primary("Clean all nodes", async () => {
        if (
          !confirm(
            "Permanently delete ALL data in Cassandra on " +
              found.reset.nodes.join(", ") +
              "?\n\n" +
              names.map(keyspaceLabel).join("\n"),
          )
        )
          return;
        lock(true);
        try {
          await start("clean", { profile: cfg.profile, confirm: found.reset });
          lock(false);
          dialog.close();
        } catch (e) {
          lock(false);
          submit.hidden = true;
          show(e.message, true);
        }
      });
      submit.className = "red";
    } catch (e) {
      show(e.message, true);
    } finally {
      lock(false);
    }
  }
  async function fixDependencies() {
    if (!review?.token || !row.installable)
      return show(
        "Run Check monitoring again. Automatic installation requires Ubuntu, APT and sudo.",
        true,
      );
    if (
      !confirm(
        "Refresh APT metadata and install " +
          row.missing.join(", ") +
          " and required dependencies on " +
          row.ip +
          "? JMX changes require a separate review.",
      )
    )
      return;
    lock(true);
    show("Installing dependencies and checking live readings…");
    const sudo_passwords = sudo.value ? { [row.ip]: sudo.value } : {};
    sudo.value = "";
    try {
      const { connection, token } = review;
      const result = await api("provision/install", {
        connection,
        token,
        selected: [row.ip],
        confirm: true,
        sudo_passwords,
      });
      showReview({ ...result, connection });
      row = result.rows.find((r) => r.ip === row.ip);
      if (row.missing.length || !row.node_token)
        throw Error(row.detail || "Dependency installation failed.");
      content.replaceChildren();
      sudo.parentElement.hidden = true;
      submit.hidden = true;
      if (row.passed || !row.kind)
        return show(
          row.passed
            ? "All metrics verified."
            : "Dependencies installed. Check the Cassandra deployment.",
        );
      await reviewJmx();
    } catch (e) {
      show(e.message, true);
      submit.hidden = true;
    } finally {
      lock(false);
    }
  }
  async function editHeap(elevated = false) {
    lock(true);
    show("Reading heap flags from jvm-server.options…");
    try {
      const data = await request("heap_read", { kind: row.kind, elevated });
      const actual = row.sample;
      const base = { kind: row.kind, revision: data.revision };
      content.innerHTML =
        '<p id="actualHeap" class="mut"></p><label class="check"><input id="heapDefaultsOnly" type="checkbox"/>Use the deployment defaults</label><div class="grid two" id="heapOnlyFields"><label>Initial heap · Xms (MiB)<input type="number" id="heapXms" min="256" max="1048576" required></label><label>Maximum heap · Xmx (MiB)<input type="number" id="heapXmx" min="256" max="1048576" required></label></div><p>Reserve memory for Cassandra off-heap allocations, the OS and file cache. Check the container limit if applicable. Runtime overrides may take precedence.</p>';
      $("actualHeap").textContent =
        actual?.heap_max_mib != null
          ? "Last JMX check · " +
            fmt(actual.heap_used_mib, 1) +
            " MiB used · " +
            fmt(actual.heap_committed_mib, 1) +
            " MiB committed · " +
            fmt(actual.heap_max_mib, 1) +
            " MiB maximum."
          : "Use Verify all metrics to check the running JVM after restart.";
      const defaults = $("heapDefaultsOnly"),
        lo = $("heapXms"),
        hi = $("heapXmx");
      defaults.checked = !Object.keys(data.heap).length;
      lo.value =
        data.heap.initial ?? Math.round(actual?.heap_initial_mib || actual?.heap_max_mib || 1024);
      hi.value = data.heap.maximum ?? Math.round(actual?.heap_max_mib || 1024);
      defaults.onchange = () => ($("heapOnlyFields").hidden = defaults.checked);
      defaults.onchange();
      if (data.backups.length) {
        const select = document.createElement("select"),
          restore = document.createElement("button");
        select.setAttribute("aria-label", "Heap backup");
        for (const id of data.backups)
          select.add(new Option(new Date(Number(id) / 1e6).toLocaleString() + " · " + id, id));
        restore.textContent = "Restore heap";
        restore.onclick = () =>
          change(
            "heap_restore",
            { ...base, backup_id: select.value },
            "Back up JVM options and restore heap flags from " + select.value + "?",
          );
        content.append(select, restore);
      }
      sudo.parentElement.hidden = row.kind === "docker" && !row.docker_root;
      primary("Save heap", () => {
        if (!defaults.checked && (!lo.reportValidity() || !hi.reportValidity())) return;
        const heap = defaults.checked ? {} : { initial: lo.valueAsNumber, maximum: hi.valueAsNumber };
        if (heap.initial > heap.maximum) return show("Initial heap cannot exceed maximum heap.", true);
        if (heap.maximum >= actual?.ram_total_mib)
          return show("Maximum heap must leave room for the rest of the host.", true);
        if (heap.initial === data.heap.initial && heap.maximum === data.heap.maximum)
          return show("The heap configuration is unchanged.");
        change(
          "heap_apply",
          { ...base, heap },
          "Back up JVM options and " +
            (defaults.checked
              ? "restore default heap sizes"
              : "set Xms to " + heap.initial + " MiB and Xmx to " + heap.maximum + " MiB") +
            "? Restart separately.",
        );
      });
      show(
        "Only heap flags on this node will change. Restart and verify the effective sizes before the next trial.",
      );
    } catch (e) {
      show(e.message, true);
      sudo.parentElement.hidden = false;
      primary("Read heap with sudo", () => editHeap(true));
    } finally {
      lock(false);
    }
  }
  if (action === "heap_read") {
    editHeap();
    return;
  }

  if (["jmx_plan", "jmx_restore", "fix"].includes(action)) {
    if (action === "fix" && row.missing.length) {
      content.textContent =
        "Install " +
        row.missing.join(", ") +
        " on this host, verify the metrics and review any remaining JMX changes.";
      sudo.parentElement.hidden = false;
      primary("Install and check", fixDependencies);
    } else if (!row.python) show("Install Python 3 before reviewing the JMX settings.", true);
    else reviewJmx();
    return;
  }
  if (action === "space") {
    reviewSpace();
    return;
  }
  if (action === "clean") {
    reviewClean();
    return;
  }
  if (action === "info" || action === "settings") {
    load();
    return;
  }
  if (action === "restart") {
    content.innerHTML =
      "<p>" +
      esc(kindName) +
      " · " +
      esc(row.database) +
      "</p><p>Restarting Cassandra temporarily interrupts requests to this node. Check cluster health and replication before continuing.</p>";
    sudo.parentElement.hidden = row.kind === "docker" && !row.docker_root;
    primary("Restart Cassandra", () =>
      change(
        "restart",
        { kind: row.kind },
        "Restart Cassandra on this node only? Active requests may fail.",
      ),
    );
    return;
  }
  const lab = /^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)/.test(row.ip);
  content.innerHTML =
    '<p>Apache Cassandra 5.0.9 · Standalone node · 1 GiB heap</p><label>Installation method<select id="installKind"><option value="native">Ubuntu · systemd service</option><option value="docker">Docker · official Cassandra image</option></select></label><p class="mut" id="installDetails"></p><label class="check" id="engineConsent"><input type="checkbox" id="installEngine">Install and enable docker.io from Ubuntu repositories</label><label class="check" id="labConsent"><input type="checkbox" id="labAccess">Allow CQL on ' +
    esc(row.ip) +
    ':9042 for an isolated lab</label><p id="cqlNotice" class="warn"></p><p>This creates an independent node. It will not join an existing cluster or replace detected data.</p>';
  const kind = $("installKind"),
    engine = $("installEngine"),
    labAccess = $("labAccess");
  $("labConsent").hidden = !lab;
  if (row.distro !== "ubuntu") kind.value = "docker";
  function options() {
    const docker = kind.value === "docker";
    $("engineConsent").hidden = !docker || row.docker_cli || row.distro !== "ubuntu";
    $("installDetails").textContent = docker
      ? "Create dbmetron-cassandra with named data and configuration volumes. The local Docker engine must be accessible."
      : "Install OpenJDK 17 if missing, verify the Apache archive and enable cassandra.service under a dedicated Linux account.";
    $("cqlNotice").textContent = labAccess.checked
      ? "CQL will listen on the private IP without authentication or TLS. Limit access to trusted lab hosts."
      : "CQL will only be available on the node itself (127.0.0.1).";
    sudo.parentElement.hidden = docker && row.docker_cli;
    if (sudo.parentElement.hidden) sudo.value = "";
  }
  kind.onchange = labAccess.onchange = options;
  options();
  primary("Install Cassandra", () => {
    if (!row.python) return show("Install Python 3 under SSH monitoring setup first.", true);
    const addEngine = !$("engineConsent").hidden && engine.checked;
    if (kind.value === "docker" && !row.docker_cli && !addEngine)
      return show(
        "A local Docker engine is required. Install it first or approve docker.io on Ubuntu.",
        true,
      );
    if (kind.value === "native" && row.distro !== "ubuntu")
      return show("Native installation requires Ubuntu.", true);
    change(
      "install",
      { kind: kind.value, engine: addEngine, network: labAccess.checked },
      "Install and start Cassandra 5.0.9 using " +
        kind.selectedOptions[0].textContent +
        "?" +
        (addEngine ? " Docker will also be installed and enabled." : "") +
        "\n" +
        $("cqlNotice").textContent,
    );
  });
}
function hardwareRows(h) {
  const data = [];
  const { cpu, network, storage } = h;
  data.push(
    ["Operating system", (h.os.name || "Linux") + " · " + h.os.kernel],
    [
      "Processor",
      (cpu.model || cpu.architecture) +
        " · " +
        fmt(cpu.physical_cores) +
        " cores · " +
        fmt(cpu.logical_cpus) +
        " logical CPUs",
    ],
    ["CPU frequency", fmt(cpu.current_mhz) + " MHz · Max " + fmt(cpu.max_mhz) + " MHz"],
    ["Memory", h.ram_total_bytes ? fmt(h.ram_total_bytes / 2 ** 30, 2) + " GiB" : "—"],
    [
      "Storage",
      storage.devices
        .map(
          (d) =>
            d.device +
            " · " +
            d.type +
            " · " +
            (d.capacity_bytes ? fmt(d.capacity_bytes / 2 ** 30, 2) + " GiB" : "—"),
        )
        .join(" / ") || "Unavailable",
    ],
    [
      "Network",
      (network.interface || "—") + " · " + fmt(network.link_mbps) + " Mbit/s · MTU " + fmt(network.mtu),
    ],
    ["Virtualization", [h.virtualization.type, h.virtualization.technology].filter(Boolean).join(" · ")],
    ["NTP synchronization", h.ntp_synchronized == null ? "Unknown" : h.ntp_synchronized ? "Yes" : "No"],
  );
  return data;
}
async function showInventory(id, view) {
  if (view.dataset.loaded) return;
  view.textContent = "Loading hardware…";
  try {
    const doc = await api("runs/" + encodeURIComponent(id) + "/environment.json");
    view.replaceChildren();
    for (const entry of doc.nodes) {
      const h = entry.hardware;
      const title = document.createElement("h3");
      title.textContent = entry.node + (entry.ip === entry.node ? "" : " · " + entry.ip);
      view.append(title);
      const db = entry.database;
      const data = [
        [
          "Database",
          db.name +
            " · " +
            (db.version ||
              (db.configured_version ? "Configured " + db.configured_version : "Unknown version")),
        ],
      ];
      if (h) {
        data.push(...hardwareRows(h));
      } else data.push(["Inventory", entry.error || "SSH monitoring was disabled."]);
      view.insertAdjacentHTML("beforeend", table(["Component", "Observed value"], data));
    }
    view.dataset.loaded = "yes";
  } catch (err) {
    view.textContent = err.message;
  }
}
function throughputPlot(counts, points, live) {
  const max = Math.max(1, ...points.map((p) => p.ops), live?.rate ?? 0);
  const step = Math.pow(10, Math.floor(Math.log10(max / 4)));
  const ceiling = Math.ceil(max / (4 * step)) * step * 4;
  const x = (n) => 88 + (counts.indexOf(n) * 852) / Math.max(1, counts.length - 1);
  const y = (ops) => 219 - (ops * 190) / ceiling;
  const color = (p) => (p === "load" ? "var(--teal)" : "var(--blue)");
  let svg =
    '<svg viewBox="0 0 982 272" role="img" aria-label="Median throughput in operations per second by thread count">';
  for (let i = 0; i <= 4; i++) {
    const v = (i * ceiling) / 4;
    svg +=
      '<path stroke="var(--line)" d="M78 ' +
      y(v) +
      ' H951"/><text x="69" y="' +
      (y(v) + 4) +
      '" text-anchor="end">' +
      fmt(v, 2) +
      "</text>";
  }
  for (const n of counts) {
    if (live?.threads === n)
      svg +=
        '<rect x="' +
        (x(n) - 23) +
        '" y="12" width="46" height="213" fill="var(--warn)" opacity=".09" rx="6"/>';
    svg += '<text x="' + x(n) + '" y="240" text-anchor="middle">' + fmt(n, 0) + "</text>";
  }
  svg += '<text x="510" y="265" text-anchor="middle">Threads</text>';
  for (const phase of ["load", "benchmark"]) {
    const series = points.filter((p) => p.phase === phase);
    if (!series.length) continue;
    svg +=
      '<polyline stroke="' +
      color(phase) +
      '" fill="none" stroke-width="2.8" points="' +
      series.map((p) => x(p.n) + "," + y(p.ops)).join(" ") +
      '"/>';
    for (const p of series) {
      const label =
        modeTitle(phase) +
        " · " +
        fmt(p.n, 0) +
        " threads · " +
        fmt(p.ops, 2) +
        " ops/s · " +
        p.samples +
        " samples";
      svg +=
        '<g transform="translate(' + x(p.n) + " " + y(p.ops) + ')"><title>' + esc(label) + "</title>";
      if (p.best) svg += '<circle r="10" stroke="' + color(phase) + '" stroke-width="1.5" fill="none"/>';
      svg +=
        (phase === "load" ? '<circle r="5"' : '<rect x="-5" y="-5" width="10" height="10" rx="1"') +
        ' stroke="' +
        color(phase) +
        '" stroke-width="2" fill="' +
        (p.partial ? "var(--card)" : color(phase)) +
        '"/></g>';
    }
  }
  if (live?.rate != null)
    svg +=
      '<circle cx="' +
      x(live.threads) +
      '" cy="' +
      y(live.rate) +
      '" r="7" stroke="var(--card)" stroke-width="2" fill="var(--warn)"><title>Latest YCSB interval · ' +
      fmt(live.rate, 1) +
      " ops/s</title></circle>";
  const reading = live
    ? '<span class="warn">' +
      modeTitle(live.trial_phase) +
      " · " +
      fmt(live.threads, 0) +
      " threads · " +
      (live.rate == null ? "waiting for YCSB" : fmt(live.rate, 1) + " ops/s live") +
      "</span>"
    : "";
  return (
    '<div class="threadPlot"><div class="section-title"><h3>Throughput by thread count · ops/s</h3>' +
    reading +
    '</div><div class="plotKey"><b>● Load</b><b>■ Benchmark</b><span>Median of successful samples · hollow markers show partial counts</span></div><div class="scroll">' +
    svg +
    "</svg></div></div>"
  );
}
function tuningReport(data, live = null) {
  if (!data) return "";
  const opts = data.options,
    scores = data.scores,
    trials = data.trials.filter((r) => ["load", "benchmark"].includes(r.phase)),
    stable = data.trials.filter((r) => ["stability", "benchmark_stability"].includes(r.phase));
  const summary = [],
    points = [];
  for (const phase of ["load", "benchmark"]) {
    for (const n of opts.threads) {
      const samples = trials.filter((r) => r.phase === phase && r.threads === n);
      if (!samples.length) continue;
      const best = scores[phase]?.find((r) => r.threads === n);
      const failures = samples.filter((r) => !r.ok && r.reason !== "Total calibration timeout").length;
      const good = samples.filter((r) => r.ok);
      const values = good.map((r) => r.ops).sort((a, b) => a - b);
      const median = values.length
        ? (values[Math.floor((values.length - 1) / 2)] + values[Math.floor(values.length / 2)]) / 2
        : null;
      const winner = best && best === scores[phase][0];
      const check = stable.find(
        (r) => r.threads === n && r.phase === (phase === "load" ? "stability" : "benchmark_stability"),
      );
      if (median != null)
        points.push({
          phase,
          n,
          ops: median,
          samples: good.length,
          partial: good.length < opts.repeats,
          best: winner,
        });
      summary.push([
        modeTitle(phase),
        n,
        good.length + " / " + opts.repeats,
        num(median),
        good.length ? num(Math.max(...good.map((r) => r.p99_ms))) : "—",
        failures
          ? failures + " failed"
          : check && !check.ok
            ? check.reason === "Total calibration timeout"
              ? "Unverified"
              : "Unstable"
            : winner
              ? check?.ok
                ? "Verified"
                : "Best"
              : best
                ? fmt((100 * best.ops) / scores[phase][0].ops, 0) + "% of best"
                : data.status === "timed_out"
                  ? "Interrupted"
                  : "Pending",
      ]);
    }
  }
  let html =
    '<p class="mut">' +
    (opts.mode ? esc(modeTitle(opts.mode)) + " · " : "") +
    esc(data.workload) +
    " · " +
    esc(data.distribution) +
    " · " +
    fmt(opts.records, 0) +
    (opts.mode === "research" ? " shared records · " : " records per load · ") +
    opts.seconds +
    " s per benchmark · " +
    trials.length +
    (data.complete
      ? " trials completed"
      : " trials of up to " + 2 * opts.repeats * opts.threads.length) +
    "</p>";
  if (opts.timeout_minutes)
    html +=
      '<p class="mut">' +
      fmt(opts.timeout_minutes, 0) +
      " min total timeout · " +
      fmt(opts.saturation_pct, 1) +
      "% saturation threshold · " +
      fmt(opts.repeats, 0) +
      " samples per count</p>";
  if (stable.length)
    html +=
      "<h3>Sustained throughput checks</h3>" +
      table(
        [
          "Phase",
          "Threads",
          "Records requested",
          "Duration (s)",
          "Early ops/s",
          "Late ops/s",
          "Outcome",
        ],
        stable.map((row) => [
          row.phase === "stability" ? "Load" : "Benchmark",
          row.threads,
          fmt(row.insertcount, 0),
          fmt(row.elapsed_s, 1),
          num(row.early_ops),
          num(row.late_ops),
          row.ok
            ? row.phase === "stability" && row.elapsed_s < opts.stability_seconds
              ? "Full dataset completed"
              : "Passed"
            : row.reason,
        ]),
      );
  if (opts.sustainable && data.status === "timed_out" && stable.filter((r) => r.ok).length < 2)
    html +=
      '<p class="warn">Time limit reached before both stability checks passed. Review unverified counts.</p>';
  if (data.status === "timed_out") {
    html +=
      '<p class="warn">' +
      (data.selection
        ? "Calibration time limit reached. The selection uses successful samples only. Configured counts are marked separately."
        : "Calibration time limit reached. Partial report.") +
      "</p>";
  }
  for (const [phase, stop] of Object.entries(data.stops || {})) {
    html +=
      '<p class="notice">' +
      esc(phase === "load" ? "Load" : "Benchmark") +
      " · " +
      esc(stop.reason) +
      (stop.skipped.length ? " Skipped " + esc(stop.skipped.join(", ")) + "." : "") +
      "</p>";
  }
  if (data.complete || data.selection) {
    html +=
      '<div class="tuneCards">' +
      ["load", "benchmark"]
        .map((phase) => {
          const item = data.selection?.[phase] ?? scores[phase]?.[0];
          if (!item) return "";
          const detail =
            item.source === "configured"
              ? "Configured fallback · no valid samples"
              : num(item.ops) +
                " ops/s · " +
                (item.samples ?? opts.repeats) +
                " / " +
                opts.repeats +
                " samples";
          return (
            "<div>" +
            modeTitle(phase) +
            " threads<strong>" +
            fmt(item.threads, 0) +
            "</strong>" +
            detail +
            "</div>"
          );
        })
        .join("") +
      "</div>";
    if (
      data.complete &&
      opts.threads.at(-1) < 4096 &&
      ["load", "benchmark"].some((p) => scores[p]?.[0]?.threads === opts.threads.at(-1))
    )
      html +=
        '<p class="mut">A winner is at the upper end of the range. Test higher counts before drawing a conclusion.</p>';
  }
  if (data.log_review?.length)
    html +=
      "<h3>Cassandra log during calibration</h3>" +
      table(
        ["Node", "Log", "Events"],
        data.log_review.map((r) => [
          r.name,
          r.status,
          Object.entries(r.events)
            .map(([k, v]) => k + " × " + v.count)
            .join(" · ") || "—",
        ]),
      );
  return (
    html +
    '<div class="tuneSplit">' +
    throughputPlot(opts.threads, points, live) +
    (summary.length
      ? table(["Phase", "Threads", "Trials", "Median ops/s", "Worst p99 (ms)", "Result"], summary)
      : "") +
    "</div>"
  );
}
function renderCalibration() {
  const data = job.calibration;
  $("liveTune").hidden = !data;
  if (!data) return;
  const remaining = job.calibration_remaining_s;
  $("calibrationClock").textContent =
    remaining == null
      ? data.elapsed_s != null
        ? fmt(data.elapsed_s, 1) + " s elapsed"
        : ""
      : Math.floor(remaining / 60) + "m " + String(remaining % 60).padStart(2, "0") + "s remaining";
  const current = busy && data.status === "running" && job.progress?.trial_phase ? job.progress : null;
  const scroll = $("tuneReport").querySelector(".threadPlot .scroll")?.scrollLeft || 0;
  $("tuneReport").innerHTML = tuningReport(data, current);
  $("tuneReport").querySelector(".threadPlot .scroll").scrollLeft = scroll;
  const measured = Object.values(data.selection || {}).some((item) => item.source === "measured");
  $("applyTune").hidden = !(measured || data.complete) || busy;
}
function modeTitle(value) {
  return value.charAt(0).toUpperCase() + value.slice(1);
}
function calibrationMode() {
  return document.querySelector('input[name="calibrationMode"]:checked').value;
}
function sampleSize(key, gb) {
  return key === "fast" ? 100000 : Number(gb) * (key === "research" ? 1000000 : 100000);
}
function showCalibrationSize(resetDuration = false) {
  const key = calibrationMode(),
    seconds = $("sampleSeconds");
  if (resetDuration) {
    seconds.min = key === "research" ? 60 : 5;
    seconds.max = key === "research" ? 120 : 600;
    seconds.value = { fast: 15, standard: 30, research: 60 }[key];
  }
  const records = sampleSize(key, $("gb").value);
  const runs =
    5 *
    $("threadRange")
      .value.trim()
      .split(/[,\s]+/).length;
  const research = key === "research";
  const size = fmt(records, 0) + " records (" + fmt(records / 1e6, 3) + " GB)";
  $("calibrationSize").textContent = research
    ? size + " loaded once in batches. All benchmark samples use the same table."
    : size +
      " per load. Up to " +
      fmt((records * runs) / 1e6, 3) +
      " GB of inserts before replication and overhead.";
  const gain = $("saturationPct").value;
  $("calibrationRule").textContent =
    "Each sweep stops after three consecutive steps without a " +
    gain +
    "% gain in median throughput, or after a failed trial.";
  const stability = $("sustainable").checked ? Number($("stabilitySeconds").value) : 0;
  const duration =
    (runs * Number(seconds.value) + (stability ? Math.max(stability, Number(seconds.value)) : 0)) / 60;
  const timeout = Number($("calibrationTimeout").value);
  $("calibrationWarning").hidden = duration < timeout;
  $("calibrationWarning").textContent =
    "The full benchmark sweep alone takes " +
    fmt(duration, 1) +
    " min before startup and loading. Increase the timeout or narrow the range if needed.";
}
function calibrationSummary(opts, gb) {
  const size = sampleSize(opts.mode, gb);
  const total = size * (opts.mode === "research" ? 1 : opts.threads.length * opts.repeats);
  return (
    modeTitle(opts.mode) +
    " · " +
    fmt(size, 0) +
    " records" +
    (opts.mode === "research" ? " shared across benchmarks" : " per load") +
    " · " +
    opts.seconds +
    " s per benchmark · " +
    opts.timeout_minutes +
    " min total timeout · " +
    opts.saturation_pct +
    "% threshold. Up to " +
    fmt(total / 1e6, 3) +
    " GB of calibration inserts before replication, snapshots and overhead." +
    (opts.sustainable
      ? " Additional sustained checks target " +
        opts.stability_seconds +
        " s each and may write up to " +
        Math.min(3, opts.threads.length) * gb +
        " GB combined."
      : "")
  );
}
function calibrationOptions() {
  const threads = $("threadRange")
    .value.trim()
    .split(/[,\s]+/)
    .map(Number);
  if (
    threads.length < 2 ||
    threads.length > 13 ||
    new Set(threads).size !== threads.length ||
    threads.some((n) => !Number.isInteger(n) || n < 1 || n > 4096)
  )
    throw Error("Enter 2 to 13 distinct integer thread counts from 1 to 4096.");
  for (const el of $("calibrationPanel").querySelectorAll('input[type="number"]'))
    if (!el.reportValidity()) throw Error("Review calibration settings.");

  return {
    threads,
    mode: calibrationMode(),
    sustainable: $("sustainable").checked,
    stability_seconds: $("sustainable").checked ? Number($("stabilitySeconds").value) : 60,
    timeout_minutes: Number($("calibrationTimeout").value),
    saturation_pct: Number($("saturationPct").value),
    seconds: Number($("sampleSeconds").value),
    repeats: 5,
  };
}
async function calibrate() {
  const t = test(),
    params = calibrationOptions(),
    threads = params.threads;
  if (t.action !== "none") throw Error("Choose a fixed topology before calibrating.");
  const runs = threads.length * params.repeats;
  if (
    !confirm(
      [
        "Calibrate on " + job.state.active.join(", ") + "?",
        mixDescription(t) + " · " + (t.access_order || t.distribution) + " · RF " + t.rf + " · " + t.cl,
        calibrationSummary(params, t.gb),
        "Up to " + runs + " load trials and " + runs + " unlimited-rate benchmarks.",
        "This stresses the cluster and creates and drops one temporary keyspace. Use a dedicated test cluster. The experiment dataset is preserved.",
      ].join("\n\n"),
    )
  )
    return;
  await start("calibrate", { ...t, calibration: params, confirm_calibration: true });
}
function applyCalibration() {
  const d = job.calibration,
    t = test();
  if (!(d?.selection || d?.complete) || busy || dirty)
    throw Error("Finish calibration and save any node edits first.");
  if (
    (d.gb != null && Number(t.gb) !== d.gb) ||
    (t.workload === "custom" &&
      (opKeys.some((k) => Number(t.mix[k]) !== d.mix?.[k]) ||
        Number(t.maxscanlength || 0) !== Number(d.maxscanlength || 0))) ||
    ["workload", "distribution", "rf", "cl", "compression"].some((k) => String(d[k]) !== String(t[k])) ||
    JSON.stringify(job.state.active) !== JSON.stringify(d.active) ||
    (mode === "ip" && d.profile !== cfg.profile)
  )
    throw Error("The workload or nodes changed. Calibrate again for these settings.");
  useCounts({
    load_threads: d.selection?.load.threads ?? d.scores.load[0].threads,
    threads: d.selection?.benchmark.threads ?? d.scores.benchmark[0].threads,
  });
  location.hash = "experiment";
  preview();
  message(
    "Manual mode selected. Both counts will be used without recalibration. " +
      (Number(t.target)
        ? "The existing target still caps throughput. Set Target ops/s to 0 for an uncapped run."
        : "Run the experiment to verify them on your full dataset."),
    false,
  );
}

function activeIps() {
  return job.state.active.map((name) => cfg.nodes.find((n) => n.name === name)?.ip);
}
function bindActions() {
  bind("calibrate", calibrate);
  bind("applyTune", applyCalibration);
  bind("useSavedThreads", () => {
    if (!job.thread_settings || dirty || busy)
      throw Error("Check the current nodes before using saved settings.");
    useCounts(job.thread_settings);
    message("Manual mode selected. Review the counts and select Run experiment.", false);
  });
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
  bind("disconnectSSH", async () => {
    await api("ssh/logout", {});
    sshSession = "";
    clearReview();
    document.querySelectorAll("input[type=password]").forEach((el) => (el.value = ""));
    message("SSH password sessions closed.", false);
  });
  $("ipPanel").oninput = ({ target }) => {
    if (target.matches(".login,[type=password]")) $("sshEnabled").checked = true;
    if (target.id === "sshEnabled" && !target.checked)
      $("ipRows")
        .querySelectorAll("input[type=password]")
        .forEach((el) => (el.value = ""));
    if (target.id === "sshUser") {
      for (const row of $("ipRows").children)
        if (!row.querySelector(".login").value.trim()) row.querySelector("[type=password]").value = "";
    }
    if (target.matches(".address,.login"))
      target.closest(".endpoint").querySelector("[type=password]").value = "";

    ipHints();
    if (target.type === "password") {
      if (!cfg.cluster.ssh_user) dirty = true;
      clearReview();
      controls();
    } else changed();
  };
  $("addIp").onclick = () => {
    ipRow().focus();
    changed();
  };
  bind("appendIps", appendIps);
  bind("connect", connect);
  $("cleanHosts").onclick = () => openNode({ ip: "" }, "clean");
  bind("inspectHosts", () => provision("check"));
  bind("verifyHosts", () => provision("verify"));
  bind("installHosts", () => provision("install"));
  $("packageList").onchange = selection;
  bind("record", () => start("record", { duration: $("duration").value, profile: cfg.profile }));
  bind("join", () => {
    const peer = cfg.nodes.find((n) => n.name === $("candidate").value);
    if (!peer) throw Error("Select a saved non-member first.");
    if (
      confirm(
        "Join " +
          peer.name +
          " (" +
          peer.ip +
          ") to " +
          cfg.cluster.name +
          "? This starts a container and redistributes data on the live cluster. Remote work may continue after cancellation.",
      )
    ) {
      return start("cluster/join", { name: peer.name, ip: peer.ip, confirm_join: true });
    }
  });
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
    await loginNodes({});
    cfg = await api("config", { engine, nodes, cluster });
    setup();
    targets();
    message("Settings saved.", false);
  });
  $("cluster").oninput = changed;
  $("nodes").oninput = ({ target }) => {
    if (target.type === "password") {
      clearReview();
      return;
    }
    target.closest("tr").querySelector("[type=password]").value = "";
    changed();
  };
  bind("chk", async () => {
    await provision("check");
    await check();
  });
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
  $("rawOutput").onchange = () => {
    $("ycsbStream").textContent = "";
    renderProgress();
  };
  $("followOutput").onchange = () => {
    if (job.progress) renderProgress();
  };
  $("coldStart").onchange = () => {
    const active = $("coldStart").checked;
    $("coldDetail").hidden = !active;
    $("warmup").disabled = active;
    if (active) {
      $("warmup").dataset.previous = $("warmup").value;
      $("warmup").value = 0;
    } else $("warmup").value = $("warmup").dataset.previous ?? schema.test.warmup.default;
    $("coldPasswords").replaceChildren();
    if (active)
      for (const ip of activeIps()) {
        const label = document.createElement("label"),
          field = passwordField("Optional sudo password");
        field.dataset.ip = ip;
        label.append(ip + " · sudo password", field);
        $("coldPasswords").append(label);
      }
  };
  $("experiment").oninput = (e) => {
    if (e.target.type === "password") return;
    executionControls();
    if (e.target.id === "workload" || e.target.id === "distribution" || e.target.closest("#mixFields")) {
      workloadInfo(e.target.id === "workload");
      $("mixNotice").textContent = "Save to reuse these settings in this browser.";
    }
    if (engine === "cassandra") {
      if (e.target.id === "threadMode") threadControls();
      if (["strictResearch", "sustainable"].includes(e.target.id)) reliabilityControls();
      if (["threads", "load_threads"].includes(e.target.id)) e.target.dataset.edited = "1";
      showCalibrationSize(e.target.name === "calibrationMode");
    }
    targets();
    preview();
  };
  bind("run", async () => {
    if (
      engine === "cassandra" &&
      (!$("threads").reportValidity() || !$("load_threads").reportValidity())
    )
      return;
    const data = test(),
      calibrated = engine === "cassandra" && data.thread_mode !== "manual";
    message("Checking the free space on every node…", false);
    const p = await api("plan", {
      ...data,
      discover: true,
      ...(calibrated ? { calibration: calibrationOptions() } : {}),
    });
    message();
    if (!p.reset) {
      if (p.load && !confirm(schema.load_warning + "?")) return;
      return start("test", { ...data, confirm_load: p.load });
    }
    const manual = data.thread_mode === "manual",
      params = manual ? null : calibrationOptions(),
      cold = $("coldStart").checked;
    if (cold && mode === "ip" && !cfg.cluster.ssh_user)
      throw Error("Enable SSH monitoring in Infrastructure and reconnect for a cold start.");
    const reset = p.reset;
    if (JSON.stringify(reset.nodes) !== JSON.stringify(activeIps()))
      throw Error("The node list changed. Refresh Infrastructure.");
    const runs = manual ? 0 : params.threads.length * 5;
    const warning = [
      ...spaceWarning(p.space),
      ...(repeatNotice ? [repeatNotice] : []),
      mixDescription(data) + " · " + (data.access_order || data.distribution),
      executionSummary(p.execution, data, cold),
      data.strict_research
        ? "Strict Research Mode · Verify every node before resetting data."
        : "Standard monitoring · Missing metrics will be reported.",
      data.load_recovery
        ? "Allow up to two retries per failed Load. Each retry removes only this attempt’s incomplete benchmark dataset and halves Load threads. Each attempt stays in Results."
        : "Stop if the Load still fails. It is not repeated with fewer threads.",
      data.load_retries
        ? "Retry a failed insert up to " +
          data.load_retries +
          " times, about 3 s apart. Results report every failed attempt."
        : "No insert retries. The first failed insert stops its Load thread and the Load fails.",
      "Run on " + cfg.cluster.name + " · " + reset.nodes.join(", ") + "?",
      manual
        ? "Manual mode · " +
          data.load_threads +
          " load threads · " +
          data.threads +
          " benchmark threads. Calibration will be skipped."
        : calibrationSummary(params, data.gb) +
          " On timeout, a phase without measurements uses its configured count (load " +
          data.load_threads +
          ", benchmark " +
          data.threads +
          ").",
      reset.keyspaces.length
        ? "PERMANENTLY DELETE ALL DATA in Cassandra to free disk space · " +
          reset.keyspaces.map(keyspaceLabel).join(", ") +
          ". All snapshots on every node are deleted too."
        : "No data was found in Cassandra. All snapshots on every node are deleted.",
      manual
        ? "Load " + data.gb + " GB of fresh data."
        : "Up to " +
          runs +
          " loads and " +
          runs +
          " uncapped benchmark trials. Five samples per count, up to " +
          Math.max(...params.threads) +
          " threads. Then load " +
          data.gb +
          " GB of fresh data.",
      cold
        ? "Cold start · restart Cassandra on every listed node after loading. This can interrupt service. Warmup is disabled."
        : "Warmup · " + data.warmup + " s",
      "Use a dedicated test cluster. Data removal cannot be undone.",
    ];
    if (!confirm(warning.join("\n\n"))) return;
    const passwords = {};
    for (const el of $("coldPasswords").querySelectorAll("input")) {
      if (cold && el.value) passwords[el.dataset.ip] = el.value;
      el.value = "";
    }
    await start("test", {
      ...data,
      confirm_load: true,
      ...(manual ? {} : { confirm_calibration: true, calibration: params }),
      confirm_reset: reset,
      confirm_recovery: data.load_recovery,
      confirm_series: p.execution,
      cold_start: cold,
      confirm_restart: cold ? reset.nodes : [],
      sudo_passwords: passwords,
    });
  });
  bind("cancel", requestCancel);
  bindLock();
  bind("refresh", runs);
  $("engine").onclick = () => {
    $("dismiss").hidden = false;
    $("picker").showModal();
  };
  $("picker").oncancel = (event) => {
    if (!engine) event.preventDefault();
  };
  $("dismiss").onclick = () => $("picker").close();
  window.addEventListener("hashchange", () => {
    message();
    if (cfg) page();
  });
}
function chart(rows) {
  if (!rows.length) return '<p class="empty">Charts will appear after the first sample.</p>';
  // Every YCSB process restarts its clock. Place Load, Run and repeated passes one after another.
  let offset = 0;
  const times = rows.map((r, i) => {
    if (i && r.sec <= rows[i - 1].sec) offset += rows[i - 1].sec;
    return offset + r.sec;
  });
  const start = times[0],
    last = times.at(-1),
    end = Math.max(last, start + 1);
  const x = (t) => 78 + ((t - start) / (end - start)) * 904;
  // Consecutive samples of one phase form a band. A load and a run are separate measurements.
  const bands = [];
  rows.forEach((r, i) => {
    if (bands.at(-1)?.phase === r.phase) bands.at(-1).to = times[i];
    else bands.push({ phase: r.phase, from: times[i], to: times[i] });
  });
  function plot(title, unit, keys) {
    const series = keys
      .filter(([key]) => rows.some((r) => r[key] != null))
      .map(([key, name, color]) => ({ name, color, values: rows.map((r, i) => [times[i], r[key]]) }));
    if (!series.length) return "";
    const top = axisTop(Math.max(...series.flatMap((s) => s.values.map((p) => p[1] ?? 0))));
    const y = (v) => 206 - (v / top) * 172;
    let s =
      '<svg viewBox="0 0 1000 244" role="img" aria-label="' +
      title +
      '"' +
      registerFigure({
        width: 1000,
        left: 78,
        right: 982,
        min: start,
        max: end,
        series,
        xLabel: "Seconds",
      }) +
      ">";
    bands.forEach((band, i) => {
      const left = i ? (x(bands[i - 1].to) + x(band.from)) / 2 : x(band.from);
      const right = i + 1 < bands.length ? (x(band.to) + x(bands[i + 1].from)) / 2 : x(band.to);
      s +=
        '<rect x="' +
        left +
        '" y="24" height="182" width="' +
        Math.max(3, right - left) +
        '" ' +
        (band.phase === "transition"
          ? 'fill="var(--warn)" opacity=".16"'
          : 'fill="var(--mut)" opacity="' + (i % 2 ? 0 : 0.07) + '"') +
        "/>";
      const name = label[band.phase] || band.phase;
      if (right - left > name.length * 7)
        s += '<text x="' + (left + 6) + '" y="17" class="band">' + esc(name) + "</text>";
    });
    for (const v of ticks(0, top))
      s +=
        '<path d="M78 ' +
        y(v) +
        ' H982" stroke="var(--line)"/><text x="69" y="' +
        (y(v) + 4) +
        '" text-anchor="end">' +
        fmt(v) +
        "</text>";
    for (const t of ticks(start, end, 6))
      s += '<text x="' + x(t) + '" y="225" text-anchor="middle">' + fmt(t) + "</text>";
    s +=
      '<text x="530" y="241" text-anchor="middle">Seconds of YCSB activity · Load and Run in sequence</text>';
    for (const { color, values } of series) {
      let path = "",
        phase = null;
      values.forEach(([t, v], i) => {
        if (v == null) {
          phase = null;
          return;
        }
        path += (phase === rows[i].phase ? "L" : "M") + x(t) + " " + y(v) + " ";
        phase = rows[i].phase;
      });
      s +=
        '<path fill="none" stroke="' +
        color +
        '" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" d="' +
        path +
        '"/>';
    }
    return (
      "<div><h3>" +
      title +
      " · " +
      unit +
      "</h3>" +
      '<div class="traceKey">' +
      legend(series) +
      "</div>" +
      '<div class="scroll">' +
      s +
      "</svg></div></div>"
    );
  }
  return (
    '<div class="chartPair">' +
    plot("Throughput", "ops/s", [["ops", "Throughput", opColors[0]]]) +
    plot(
      "p99 latency",
      "ms",
      opKeys.map((k, i) => [k + "_p99_ms", operations[k], opColors[i]]),
    ) +
    "</div>"
  );
}
const hostMetrics = [
  ["cpu_pct", "CPU (%)"],
  ["ram_pct", "RAM (%)"],
  ["ram_used_mib", "RAM (MiB)"],
  ["rx_mbps", "RX (Mbit/s)"],
  ["tx_mbps", "TX (Mbit/s)"],
  ["container_cpu_cores", "Container CPU (cores)"],
  ["container_ram_mib", "Container RAM (MiB)"],
];
const hostHeads = hostMetrics.map(([key, title]) => title);
const hostValues = (r, suffix = "") => hostMetrics.map(([key]) => num(r[key + suffix]));
function sparkline(samples, key) {
  const values = samples.map((r) => r[key]);
  if (!values.some((v) => v != null)) return "";
  const ceiling = key.endsWith("pct") ? 100 : Math.max(...values.filter(Number.isFinite), 0.001);
  const points = values.map((v, i) => [
    (100 * i) / Math.max(1, values.length - 1),
    23 - (21 * v) / ceiling,
  ]);
  const path = points
    .map(([x, y], i) =>
      values[i] == null ? "" : (i === 0 || values[i - 1] == null ? "M" : "L") + x + "," + y,
    )
    .join(" ");
  return (
    '<svg aria-hidden="true" viewBox="0 0 100 25" preserveAspectRatio="none"><path fill="none" stroke="currentColor" stroke-width="1.7" vector-effect="non-scaling-stroke" d="' +
    path +
    '"/></svg>'
  );
}
function hostCards() {
  const hosts = Object.entries(job.hosts || {});
  $("coverage").textContent = hosts.length
    ? Object.keys(job.latest).length +
      " / " +
      hosts.length +
      (busy ? " reporting" : " with final samples")
    : "";
  $("hostCards").innerHTML = hosts
    .map(([name, ip]) => {
      const row = Object.hasOwn(job.latest, name) ? job.latest[name] : null;
      const error = Object.hasOwn(job.errors, name) ? job.errors[name] : "";
      let card =
        '<div class="host"><div class="section-title"><strong>' +
        esc(name) +
        "</strong><span>" +
        esc(ip === name ? "" : ip) +
        "</span></div>";
      if (!row)
        return (
          card +
          '<p class="' +
          (error ? "warn" : "mut") +
          '">' +
          esc(error || (busy ? "Waiting for a paired sample…" : "No measurement recorded.")) +
          "</p></div>"
        );
      card +=
        '<p class="mut">' +
        esc(row.interface) +
        " · " +
        fmt(row.elapsed_s, 1) +
        " s · " +
        esc(label[row.phase] || row.phase) +
        '</p><div class="signals">';
      for (const [key, title, unit] of [
        ["cpu_pct", "CPU", "%"],
        ["ram_pct", "RAM", "%"],
        ["rx_mbps", "RX", "Mbit/s"],
        ["tx_mbps", "TX", "Mbit/s"],
      ]) {
        card +=
          "<div><span>" +
          title +
          "</span><strong>" +
          num(row[key]) +
          " <small>" +
          unit +
          (key.endsWith("pct") && row[key] >= 90 ? ' · <b class="warn">High</b>' : "") +
          "</small></strong>" +
          (key.endsWith("pct")
            ? '<div class="meter"><div style="width:' + Math.min(100, row[key] || 0) + '%"></div></div>'
            : "") +
          sparkline(job.trends[name] || [], key) +
          "</div>";
      }
      return card + "</div></div>";
    })
    .join("");
}
// CPU and network of the controller. The assessment comes from the controller as well.
const clientSignals = [
  ["cpu_pct", "CPU", "%"],
  ["ycsb_cpu_cores", "YCSB process", "cores"],
  ["rx_mbps", "RX", "Mbit/s"],
  ["tx_mbps", "TX", "Mbit/s"],
];
function clientVerdict(found, prefix = "") {
  if (!found) return "";
  const problem = ["client", "both", "shared", "stall"].includes(found.code);
  return '<p class="notice' + (problem ? " problem" : "") + '">' + esc(prefix + found.text) + "</p>";
}
function clientPanel() {
  const c = job.client;
  $("clientPanel").hidden = !c;
  if (!c) return;
  const row = c.latest;
  $("clientInfo").textContent = row
    ? [
        row.interface,
        row.logical_cpus + " logical CPUs",
        row.link_mbps ? fmt(row.link_mbps, 0) + " Mbit/s link" : "",
        label[row.phase] || row.phase,
      ]
        .filter(Boolean)
        .join(" · ")
    : "";
  let html = c.error ? '<p class="warn">' + esc(c.error) + "</p>" : "";
  if (row)
    html +=
      clientVerdict(c.assessment, "Last minute · ") +
      '<div class="signals clientSignals">' +
      clientSignals
        .map(
          ([key, title, unit]) =>
            "<div><span>" +
            title +
            "</span><strong>" +
            num(row[key]) +
            " <small>" +
            unit +
            (key === "tx_mbps" && row.link_pct != null
              ? " · " + fmt(row.link_pct, 1) + "% of link speed"
              : "") +
            "</small></strong>" +
            (key === "cpu_pct"
              ? '<div class="meter"><div style="width:' +
                Math.min(100, row[key] || 0) +
                '%"></div></div>'
              : "") +
            sparkline(c.trend, key) +
            "</div>",
        )
        .join("") +
      "</div>";
  else if (!c.error)
    html += '<p class="mut">' + (busy ? "Waiting for a sample…" : "No measurement recorded.") + "</p>";
  $("clientUsage").innerHTML = html;
}
function clientReport(r) {
  const phases = ["load", "before", "transition", "after"].filter((k) => r.client?.[k]);
  let html = "";
  if (r.client_warning) html += '<p class="warn">' + esc("YCSB machine · " + r.client_warning) + "</p>";
  if (!phases.length) return html;
  html += "<h3>YCSB machine · client or Cassandra limit</h3>";
  for (const k of phases) html += clientVerdict(r.client[k].assessment, label[k] + " · ");
  const pair = (v, key) => num(v[key + "_mean"]) + " / " + num(v[key + "_peak"]);
  return (
    html +
    table(
      [
        "Phase",
        "Interface",
        "Samples",
        "Logical CPUs",
        "CPU (%)",
        "YCSB process (cores)",
        "RX (Mbit/s)",
        "TX (Mbit/s)",
        "Link used (%)",
      ],
      phases.map((k) => {
        const v = r.client[k];
        return [
          label[k],
          v.interface || "—",
          v.samples,
          v.logical_cpus,
          ...["cpu_pct", "ycsb_cpu_cores", "rx_mbps", "tx_mbps", "link_pct"].map((key) => pair(v, key)),
        ];
      }),
    ) +
    '<p class="mut">Mean / peak of the machine that runs YCSB. CPU covers the whole machine. A mean of 80% or more counts as near the limit. This is evidence, not proof of the cause.</p>'
  );
}
function durationText(seconds) {
  const total = Math.max(0, Math.floor(seconds));
  return [Math.floor(total / 3600), Math.floor(total / 60) % 60, total % 60]
    .map((part) => String(part).padStart(2, "0"))
    .join(":");
}

let lastTimingUpdate = 0;
function renderTiming() {
  const timing = job.timing;
  $("runTime").hidden = !timing;
  if (!timing) return;
  const delta = busy ? Math.max(0, (performance.now() - lastTimingUpdate) / 1000) : 0;
  const stale = delta > 7;
  const remaining = timing.remaining_s;
  const projected = busy && remaining != null && !stale && remaining > 0;
  $("elapsedTime").textContent = durationText(timing.elapsed_s + (stale ? 0 : delta));
  $("remainingTime").textContent = projected
    ? durationText(Math.max(1, Math.ceil(remaining - delta)))
    : !busy
      ? remaining === 0
        ? "00:00:00"
        : "—"
      : stale
        ? "—"
        : "Estimating…";
  $("finishBlock").hidden = !projected;
  if (projected) {
    const end = new Date(Date.now() + 1000 * Math.max(1, remaining - delta));
    const sameDay = end.toDateString() === new Date().toDateString();
    $("finishTime").textContent = end.toLocaleString("en-GB", {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      ...(sameDay ? {} : { day: "numeric", month: "short" }),
    });
  }
  $("timeNote").textContent = stale ? "Waiting for a controller update." : timing.note;
  $("timeNote").hidden = !$("timeNote").textContent;
}
setInterval(() => {
  if (busy && !$("monitor").hidden) renderTiming();
}, 1000);

function renderProgress() {
  batchProgress();
  const p = job.progress;
  $("liveYcsb").hidden = $("liveOutput").hidden = !p;
  if (!p) return;
  $("overallPct").textContent = fmt(p.percent, 1) + "%";
  $("overallBar").value = p.percent;
  $("stepTitle").textContent = p.title;
  $("stepBar").hidden = !p.total;
  $("stepDetail").textContent = "";
  if (p.total) {
    const percent = Math.max(
      (100 * p.current) / p.total,
      p.time_limit ? (100 * p.seconds) / p.time_limit : 0,
    );
    $("stepBar").value = percent;
    $("stepDetail").textContent =
      fmt(p.current, 0) +
      " / " +
      fmt(p.total, 0) +
      " " +
      p.unit +
      (p.time_limit ? " or " + p.seconds + " / " + p.time_limit + " seconds" : "") +
      " · " +
      fmt(percent, 1) +
      "%" +
      (p.rate != null ? " · " + fmt(p.rate, 1) + " ops/s" : "");
  }
  const stream = $("ycsbStream");
  if ($("followOutput").checked || !stream.textContent || stream.dataset.id !== job.run_id) {
    stream.dataset.id = job.run_id;
    stream.textContent = (
      $("rawOutput").checked
        ? job.output
        : job.output.map((line) => line.replace(/; est completion in [^\[\r\n]+/i, "; "))
    ).join("\n");
    stream.scrollTop = stream.scrollHeight;
  }
}
function monitor() {
  renderTiming();
  renderProgress();
  renderCalibration();
  clientPanel();
  storagePanel();
  ycsbPanel();
  hostCards();
  renderLiveJmx();
  const resourcesOnly = !!job.kind || !job.series.length;
  $("performance").hidden = $("kpis").hidden = resourcesOnly;
  $("recordPanel").hidden = busy;
  $("phase").textContent = [job.title, label[job.status], busy ? label[job.phase] : ""]
    .filter(Boolean)
    .join(" · ");
  $("kpis").innerHTML = resourcesOnly ? "" : kpiTiles();
  $("chart").innerHTML = chart(job.series);
  const latest = Object.values(job.latest);
  const columns = mode === "ip" ? 5 : hostHeads.length;
  $("latest").innerHTML = latest.length
    ? table(
        ["Node", "Interface", "Phase", "Time (s)", ...hostHeads.slice(0, columns)],
        latest.map((x) => [
          x.node,
          x.interface,
          label[x.phase],
          fmt(x.elapsed_s, 1),
          ...hostValues(x).slice(0, columns),
        ]),
      )
    : busy && Object.keys(job.hosts).length
      ? ""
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
function reliabilityReport(m) {
  let html = "";
  const test = m.test || {},
    f = m.failure_diagnostics;
  if (test.load_recovery)
    html +=
      '<p class="notice">Load attempt ' +
      fmt(test.attempt || 1, 0) +
      " of up to 3 · " +
      fmt(test.load_threads, 0) +
      " threads" +
      (test.retry_of ? " · Previous attempt " + esc(test.retry_of) : "") +
      "</p>";
  const retried = m.result?.phases?.load?.errors;
  if (m.result?.phases?.load?.verified_records && retried)
    html +=
      '<p class="warn">Load · ' +
      fmt(retried, 0) +
      " insert attempts failed and were retried. Every record is stored. Load throughput includes the waits. Load latency covers successful attempts only, so do not compare it with a Load without retries.</p>";
  if (m.measurement?.thread_counts?.locked)
    html += '<p class="mut">Strict Research Mode · Thread counts locked</p>';
  if (m.clean_start?.length) {
    const issue = m.clean_start.some((r) => !r.clean);
    html +=
      "<details" +
      (issue ? " open" : "") +
      "><summary>Clean start · " +
      (issue ? "Some data remained" : "Every node clean") +
      "</summary>" +
      table(
        ["Node", "Status", "Snapshots cleared (MB)", "Details"],
        m.clean_start.map((r) => [
          r.ip,
          r.clean ? "Clean" : "Not fully clean",
          fmt(r.cleared_bytes / 1e6, 1),
          r.detail || "—",
        ]),
      ) +
      "</details>";
  }
  if (m.disk_preflight?.length) {
    const issue = m.disk_preflight.some((r) => r.status !== "OK");
    html +=
      "<details" +
      (issue ? " open" : "") +
      "><summary>Disk space preflight · " +
      (issue ? "Review capacity" : "Passed") +
      "</summary>" +
      table(
        ["Stage", "Node", "Free (GB)", "Next stage (GB)", "Full plan (GB)", "Status"],
        m.disk_preflight.map((r) => [
          r.stage,
          r.node,
          r.free_bytes == null ? "—" : fmt(r.free_bytes / 1e9, 2),
          fmt(r.required_bytes / 1e9, 2),
          fmt(r.projected_bytes / 1e9, 2),
          r.status,
        ]),
      ) +
      '<p class="mut">Based on replication and 2× logical volume. Free space uses the least available Cassandra data filesystem. Watch means the full sweep may not fit. DBMetron rechecks before exceeding the estimate. Allow for snapshots and other workloads.</p></details>';
  }
  if (!f) return html;
  html += "<h3>Failure diagnostics · " + esc(label[f.phase] || f.phase) + "</h3>";
  if (f.goal)
    html +=
      "<p>" +
      fmt(f.driver.inserted, 0) +
      " / " +
      fmt(f.goal, 0) +
      " confirmed inserts · " +
      fmt(f.driver.insert_errors, 0) +
      " reported errors</p>";
  html += "<p>Driver · " + esc(f.driver.exceptions.join(", ") || "No exception type recorded") + "</p>";
  html +=
    '<p class="mut">' +
    (f.first_error_s == null
      ? "Last available phase samples"
      : "First reported error near " + fmt(f.first_error_s, 1) + " s · adjacent samples") +
    ". These observations do not establish cause.</p>";
  html += table(
    [
      "Node",
      "Samples",
      "CPU %",
      "RAM %",
      "Heap %",
      "GC ms",
      "Disk %",
      "Await ms",
      "Pending compactions",
    ],
    f.nodes.map((n) => [
      n.name,
      n.samples,
      ...[
        "cpu_pct",
        "ram_pct",
        "heap_pct",
        "gc_ms",
        "disk_util_pct",
        "disk_await_ms",
        "pending_compactions",
      ].map((k) => fmt(n.peaks[k], 1)),
    ]),
  );
  for (const n of f.nodes) {
    html +=
      "<h4>" +
      esc(n.name) +
      " · Peak signals</h4><p>" +
      esc(n.signals.join(" · ") || (n.samples ? "No threshold crossed" : "No node samples")) +
      "</p>";
    html +=
      "<p>Cassandra log · " + esc([n.log.source, n.log.status].filter(Boolean).join(" · ")) + "</p>";
    if (Object.keys(n.log.events).length)
      html += table(
        ["Event", "Occurrences", "Last node time"],
        Object.entries(n.log.events).map(([k, v]) => [k, v.count, v.last_node_time || "—"]),
      );
  }
  return html + "<ul>" + f.advice.map((v) => "<li>" + esc(v) + "</li>").join("") + "</ul>";
}
function historyItem(m) {
  const t = m.test || {},
    r = m.result || {},
    ph = r.phases || {},
    resources = r.resources || {},
    warn = r.monitor_warnings || {};
  const state = m.complete
    ? Object.keys(warn).length ||
      Object.keys(r.load_warnings || {}).length ||
      r.monitoring_validation?.passed === false ||
      r.instrumentation_notes?.length
      ? "Partial metrics"
      : Object.values(ph).some((p) => p.errors > 0)
        ? "Completed with errors"
        : "Completed"
    : m.id === job.run_id && busy
      ? "Running"
      : m.status === "timed_out" ||
          (m.calibration?.status === "timed_out" && !m.calibration?.result?.selection)
        ? "Calibration timed out"
        : m.status === "cancelled"
          ? "Cancelled"
          : "Incomplete";
  const phases = ["observe", "load", "before", "transition", "after"];
  const availableOps = opKeys.filter((k) =>
    Object.values(ph).some((p) => p[k + "_p99_median_ms"] != null),
  );
  const summary = phases
    .filter((k) => ph[k])
    .map((k) => {
      const p = ph[k];
      return [
        label[k],
        p.intervals,
        num(p.ops_mean),
        ...availableOps.flatMap((k) => [num(p[k + "_p99_median_ms"]), num(p[k + "_p99_worst_ms"])]),
        fmt(p.errors),
      ];
    });
  const columns = m.connection_mode === "ip" ? 5 : hostHeads.length;
  const data = phases.flatMap((k) =>
    Object.entries(resources[k] || {}).map(([n, v]) => [
      label[k],
      n,
      v.interface,
      v.samples,
      ...hostValues(v, "_mean").slice(0, columns),
    ]),
  );
  const peaks = phases.flatMap((k) =>
    Object.entries(resources[k] || {}).map(([name, v]) => [
      label[k],
      name,
      v.interface,
      v.samples,
      ...hostValues(v, "_peak").slice(0, columns),
    ]),
  );
  let html =
    '<section class="runRow">' +
    runSelector(m) +
    '<details class="run" data-run="' +
    esc(m.id) +
    '"><summary>' +
    runCells(m, state) +
    "</summary>";
  html += '<p class="mut">' + esc(m.id) + "</p>" + againButton(m);
  if (m.elapsed_s != null && !m.kind) html += "<p>Elapsed time · " + durationText(m.elapsed_s) + "</p>";
  if (m.kind && m.connection_mode === "managed") {
    html += '<p class="mut">' + esc(m.nodes.map((n) => n.name + " · " + n.ip).join(" / ")) + "</p>";
  }
  if (m.connection_mode === "ip") {
    html +=
      '<p class="mut">IP connection · ' +
      esc((m.nodes || []).map((n) => n.ip).join(", ")) +
      (t.keyspace ? " · " + esc(t.keyspace) : "") +
      "</p>";
    if (m.measurement?.host_monitoring === false)
      html += '<p class="mut">YCSB metrics only. SSH monitoring was disabled.</p>';
  }
  if (["manual", "shared"].includes(t.thread_mode))
    html +=
      (t.thread_mode === "shared" ? "<p>Series calibration · " : "<p>Manual selection · ") +
      fmt(t.load_threads, 0) +
      " load threads · " +
      fmt(t.threads, 0) +
      " benchmark threads · " +
      (t.cold_start ? "Cold start" : "Standard start") +
      "</p>";
  if (r.monitoring_validation) {
    const v = r.monitoring_validation;
    html +=
      "<h3>" +
      (v.strict ? "Strict Research Mode" : "Monitoring preflight") +
      "</h3><p class='" +
      (v.passed ? "ok" : "warn") +
      "'>" +
      (v.passed ? "Monitoring checks passed" : esc(v.failures.join(" · "))) +
      "</p>";
  }
  if (m.calibration) {
    const c = m.calibration;
    if (c.complete || c.result?.selection)
      html +=
        "<p>Load · " +
        fmt(t.load_threads, 0) +
        " threads &nbsp; Benchmark · " +
        fmt(t.threads, 0) +
        " threads</p>";
    html +=
      "<details><summary>Automatic calibration · " +
      (t.cold_start ? "Cold start" : "Standard start") +
      "</summary>" +
      tuningReport({ ...t, options: c.options, ...c.result, complete: c.complete, status: c.status }) +
      "<p>Calibration keyspace · " +
      esc(c.cleanup) +
      "</p></details>";
    for (const item of m.cold_restarts || [])
      html += "<p>" + esc(item.ip) + " · ready in " + fmt(item.seconds, 1) + " s</p>";
  }
  if (m.kind === "calibration") {
    html += tuningReport({ ...t, options: m.options, ...r, complete: m.complete, status: m.status });
    html += "<p>Temporary keyspace · " + esc(m.cleanup) + "</p>";
  }
  if (t.workload)
    html += "<p>" + esc(mixDescription(t) + " · " + (t.access_order || t.distribution)) + "</p>";
  if (t.note) html += "<p>" + esc(t.note) + "</p>";
  if (m.stopped_early) html += '<p class="mut">Recording stopped early by the operator.</p>';
  html += reliabilityReport(m);
  if (m.error) html += '<p class="error">' + esc(m.error) + "</p>";
  if (m.error_log && m.files.includes("errors.log"))
    html +=
      '<p class="' +
      (m.error_log.entries ? "warn" : "mut") +
      '">Error log · ' +
      (m.error_log.entries
        ? fmt(m.error_log.entries, 0) + (m.error_log.entries === 1 ? " entry" : " entries")
        : "no errors reported") +
      ' · <a download href="/api/runs/' +
      encodeURIComponent(m.id) +
      '/errors.log">errors.log</a></p>';
  for (const [n, e] of Object.entries(warn)) html += '<p class="warn">' + esc(n + " · " + e) + "</p>";
  if (r.transition_seconds != null)
    html +=
      "<p>Transition · " +
      fmt(r.transition_seconds) +
      " s" +
      (r.network_gb == null
        ? ""
        : " · Node traffic · " + fmt(r.network_gb) + " GB · " + fmt(r.network_mb_s) + " MB/s") +
      "</p>";
  if (!m.kind) html += runResearch(m);
  if (summary.length || Object.keys(resources).length) html += '<div class="hostTimeline"></div>';
  if (summary.length)
    html +=
      "<h3>YCSB performance</h3>" +
      table(
        [
          "Phase",
          "Intervals",
          "Mean ops/s",
          ...availableOps.flatMap((k) => [operations[k] + " p99 median", operations[k] + " p99 max"]),
          "Errors",
        ],
        summary,
      ) +
      '<p class="mut">Latency is in milliseconds. Each phase shows the median and maximum of its interval p99 values. Intervals belong to the phase in which they end.</p>';
  html += storageReport(r.storage) + ycsbReport(m) + clientReport(r);
  if (data.length)
    html +=
      "<h3>Average resource usage by node</h3>" +
      table(["Phase", "Node", "Interface", "Samples", ...hostHeads.slice(0, columns)], data) +
      "<h3>Peak resource usage by node</h3>" +
      table(["Phase", "Node", "Interface", "Samples", ...hostHeads.slice(0, columns)], peaks) +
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
    "</div></details>" +
    deleteButton(m) +
    "</section>"
  );
}
async function runs() {
  const items = await api("runs"),
    open = [...document.querySelectorAll(".run[open]")].map((e) => e.dataset.run || e.dataset.group);
  const shown = items.filter((item) => item.engine === engine);
  $("runs").innerHTML = shown.length
    ? runHeader() + groupedHistory(shown)
    : '<section class="empty">No results yet.</section>';
  const currentItems = shown;
  setupResults(currentItems);
  renderStudies(currentItems);
  renderIndicators(currentItems);
  setupGroups(currentItems, open);
  document.querySelectorAll(".run[data-run]").forEach((e) => {
    const target = e.querySelector(".hostTimeline");
    if (target)
      e.addEventListener("toggle", () => {
        if (e.open && !target.childElementCount)
          runPanels(
            target,
            currentItems.find((m) => m.id === e.dataset.run),
          );
      });
    e.open = open.includes(e.dataset.run);
    if (e.querySelector('a[href$="/environment.json"]')) {
      const info = document.createElement("details");
      info.className = "hardware";
      info.innerHTML = "<summary>View hardware by node</summary><div></div>";
      e.querySelector(".links").before(info);
      info.ontoggle = () => {
        if (info.open) showInventory(e.dataset.run, info.lastElementChild);
      };
    }
  });
}
async function tick() {
  const key = engine,
    previousMode = mode,
    j = await api("job");
  if (key !== engine || previousMode !== mode) return;
  const change = JSON.stringify(j.state) !== JSON.stringify(job.state);
  noteStatus(j);
  job = j;
  lastTimingUpdate = performance.now();
  const finished = busy && j.status !== "running";
  busy = j.status === "running";
  const st = j.state;
  $("status").className = "state " + j.status;
  $("status").textContent = [j.title, label[j.status]].filter(Boolean).join(" · ");
  $("members").textContent =
    (mode === "ip" ? "Node IPs · " : "Cluster members · ") +
    (st.active.join(", ") || "none") +
    (st.stopped ? " (stopped)" : "");
  $("dataset").textContent = "Dataset · " + (st.dataset ? st.dataset.gb + " GB" : "—");
  if (
    change &&
    $("coldStart").checked &&
    JSON.stringify([...$("coldPasswords").querySelectorAll("input")].map((e) => e.dataset.ip)) !==
      JSON.stringify(activeIps())
  ) {
    $("coldStart").checked = false;
    $("coldStart").onchange();
  }
  const saved = j.thread_settings;
  if ($("savedTune").dataset.run !== (saved?.run_id || "none")) {
    $("savedTune").dataset.run = saved?.run_id || "none";
    $("savedTune").textContent = saved
      ? "Last saved · Load " +
        saved.load_threads +
        (saved.selection?.load?.source === "configured" ? " threads (fallback)" : " threads") +
        " · Benchmark " +
        saved.threads +
        (saved.selection?.benchmark?.source === "configured" ? " threads (fallback)" : " threads") +
        " · " +
        mixDescription(saved) +
        " · " +
        saved.distribution +
        (saved.calibration?.mode ? " · " + modeTitle(saved.calibration.mode) : "")
      : "No saved thread settings for these nodes yet.";
    $("useSavedThreads").hidden = !saved;
    if ($("threadMode").value === "automatic") {
      for (const id of ["load_threads", "threads"])
        if (!$(id).dataset.edited) $(id).value = saved?.[id] ?? schema.test[id].default;
    }
  }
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
  // A job changes the free space. Replace the values read before it started.
  if (finished && review?.connection && !dirty && !provisioning && !$("nodeDialog").open)
    provision("check", review.connection).catch(() => {});
}
async function selectEngine(key, requestedMode = mode) {
  engine = key;
  const modes = catalog.databases[key].modes;
  mode = modes.includes(requestedMode) ? requestedMode : modes[0];
  planId++;
  try {
    localStorage.setItem("dbmetron.mode", mode);
  } catch {
    /* Storage is optional. */
  }
  schema = mode === "ip" ? catalog.ip_engines[key] : catalog.engines[key];
  formReady = false;
  cfg = await api("config");
  $("engine").textContent = schema.label + "  ▾";
  $("checks").replaceChildren();
  $("nstat").hidden = true;
  setup();
  prepareForm();
  await tick();
  await listProfiles();
  page();
}
async function init() {
  fillGlossary();
  catalog = await api("engines");
  $("ver").textContent = "v" + catalog.version;
  $("interval").textContent = "Sampling interval · " + catalog.interval + " s";
  $("pickerVersion").textContent = "v" + catalog.version;
  bindActions();
  bindProfiles();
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
  async function choose(key) {
    if (engine && dirty && !confirm("Discard unsaved changes?")) return;
    if (engine) history.replaceState(null, "", "#setup");
    await selectEngine(key, engine ? mode : preference);
    if (!catalog.running && profile === "monitor" && mode === "ip" && !cfg.cluster.ssh_user) {
      $("sshEnabled").checked = true;
      ipHints();
      if (cfg.nodes.length) changed();
    }
    $("picker").close();
  }
  for (const [key, db] of Object.entries(catalog.databases)) {
    const card = document.createElement("button");
    card.className = "database";
    const ip = catalog.ip_engines[key];
    const fields = (ip || catalog.engines[key]).specific.map(
      (k) => (ip || catalog.engines[key]).test[k].label,
    );
    card.innerHTML =
      "<strong>" +
      esc(db.label) +
      "</strong><span>" +
      esc(db.summary) +
      '</span><span class="capabilities">' +
      (ip ? "<b>" + esc(ip.protocol) + " · " + esc(ip.default_port) + "</b>" : "") +
      (db.modes.includes("managed") ? "<b>Docker management</b>" : "") +
      "</span><span>" +
      esc(fields.join(" · ")) +
      '</span><span class="proceed">Configure ' +
      esc(db.label) +
      " →</span>";
    card.onclick = async () => {
      card.disabled = true;
      try {
        await choose(key);
      } catch (e) {
        $("pickTitle").textContent = e.message;
      } finally {
        card.disabled = false;
      }
    };
    $("databases").append(card);
  }
  if (catalog.running) {
    await selectEngine(
      catalog.running.split(".")[0],
      catalog.running.endsWith(".ip") ? "ip" : "managed",
    );
  } else $("picker").showModal();
  async function poll() {
    if (!cfg) {
      setTimeout(poll, 2000);
      return;
    }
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
