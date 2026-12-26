"use strict";
const $ = (id) => document.getElementById(id);
const token = location.hash.slice(1) || sessionStorage.getItem("setup");
if (token) sessionStorage.setItem("setup", token);
history.replaceState(null, "", "/");
let info,
  step,
  profile = "ip",
  pending = false;
const views = ["system", "config", "progress", "success", "closed"];
async function request(path, data = {}) {
  const response = await fetch("/" + path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Setup-Token": token || "" },
    body: JSON.stringify(data),
  });
  const result = await response.json();
  if (!response.ok) throw Error(result.error || "Reopen the private link from the installer.");
  return result;
}
function error(message = "") {
  $("error").textContent = message;
  $("error").hidden = !message;
}
function show(index) {
  step = index;
  views.forEach((v, i) => ($(v).hidden = index !== i));
  Array.from($("steps").children).forEach((el, i) => {
    el.className = i < index ? "done" : "";
    if (i === index) el.setAttribute("aria-current", "step");
    else el.removeAttribute("aria-current");
  });
  $("back").hidden = step !== 1 && step !== 0;
  $("back").textContent = step === 0 ? "Rescan" : "Back";
  $("primary").textContent = [
    "Continue",
    info?.installed === info?.version
      ? "Repair installation"
      : info?.installed
        ? "Update installation"
        : "Install DBMetron",
    "Installing…",
    "Launch DBMetron",
    "",
  ][step];
  $("primary").hidden = step === 4;
  $("exit").hidden = step === 2 || step === 4;
  $("primary").disabled = step === 2;
  error();
}
function element(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}
function row(name, value, action) {
  const el = document.createElement("div");
  el.append(element("b", name), element("span", value));
  if (action) {
    const badge = element("small", action);
    badge.className = action.toLowerCase();
    el.append(badge);
  }
  return el;
}
function report() {
  const s = info;
  $("version").textContent = "v" + s.version;
  $("hardware").replaceChildren(
    ...[s.system, s.arch, s.cores + " CPUs", s.ram + " GiB RAM", s.free + " GiB free"].map((text) =>
      element("span", text),
    ),
  );
  const status = (ok) => (ok ? "Ready" : "Install");
  $("checks").replaceChildren(
    row("Python", s.python, "Ready"),
    row("Python packages", s.packages.join(" · ").replaceAll("==", " "), status(s.ready)),
    row("Java 17", s.java || "Private Temurin runtime", status(s.java)),
    row("YCSB 0.17.0", "Cassandra binding", status(s.ycsb)),
    row("SSH client", s.ssh ? "Available" : "Missing", s.ssh ? "Ready" : "Optional"),
  );
  $("detected").textContent =
    (s.installed
      ? "DBMetron " + s.installed + " is installed. Updates keep existing settings and results."
      : "Setup will create a private installation for your account.") +
    " Review the plan before installing.";
}
function plan() {
  profile = document.querySelector("input:checked").value;
  const downloads = [];
  if (!info.ready) downloads.push("Python packages from PyPI");
  if (!info.java) downloads.push("Temurin 17 from GitHub");
  if (!info.ycsb) downloads.push("YCSB from GitHub");
  $("plan").textContent =
    (downloads.length
      ? "Download " + downloads.join(", ") + ". "
      : "Reuse the verified dependencies. ") +
    "Install DBMetron " +
    info.version +
    " and add a desktop menu launcher.";
  $("paths").replaceChildren(row("Controller", info.location), row("Data", info.data));
  const blocked = profile !== "ip" && !info.ssh;
  $("primary").disabled = blocked;
  error(
    blocked
      ? "SSH is missing. On Ubuntu run sudo apt install openssh-client, then go back and rescan. On macOS check /usr/bin/ssh."
      : "",
  );
}
async function scan() {
  info = await request("scan");
  report();
  show(0);
}
async function status() {
  const state = await request("status");
  if (state.phase === "idle") return scan();
  profile = state.profile;
  if (state.phase === "ready") {
    if (!info) {
      info = await request("scan");
      report();
    }
    show(3);
    $("next").textContent =
      profile === "managed"
        ? "Choose your database, then add prepared Docker hosts in Infrastructure."
        : "Choose your database, then enter the node IP addresses in Infrastructure" +
          (profile === "monitor" ? " and your SSH username." : ".");
    $("shortcut").textContent = info.system.startsWith("macOS")
      ? "Open DBMetron from your home Applications folder."
      : "Open DBMetron from your applications menu, or run ./install.sh --launch from the source directory.";
    return;
  }
  show(2);
  $("percent").textContent = state.progress + "%";
  document.querySelector("progress").value = state.progress;
  $("log").replaceChildren(...state.logs.map((line) => element("li", line)));
  const failed = state.phase === "failed";
  $("headline").textContent = failed ? "Installation stopped" : "Installing DBMetron";
  $("description").textContent = failed
    ? "Correct the issue and check the system again."
    : "Keep the installer running while it prepares your controller.";
  if (failed) {
    error(state.error);
    $("exit").hidden = false;
    $("primary").textContent = "Check again";
    $("primary").disabled = false;
  } else setTimeout(() => act(status), 800);
}
async function act(fn) {
  if (pending) return;
  pending = true;
  const buttons = document.querySelector("footer");
  buttons.inert = true;
  try {
    await fn();
  } catch (e) {
    error(
      e.message === "Failed to fetch"
        ? "The installer is unavailable. Reopen DBMetron Installer and use its new private link."
        : e.message,
    );
    if (!info || step === 2) {
      $("primary").textContent = "Reconnect";
      $("primary").disabled = false;
    }
  } finally {
    buttons.inert = false;
    pending = false;
  }
}
$("choices").onchange = plan;
$("back").onclick = () => act(async () => (step === 0 ? scan() : show(0)));
$("exit").onclick = () =>
  act(async () => {
    await request("exit");
    sessionStorage.removeItem("setup");
    show(4);
  });
$("primary").onclick = () =>
  act(async () => {
    if (!info || $("primary").textContent === "Reconnect") return status();
    if (step === 0) {
      show(1);
      plan();
    } else if (step === 1) {
      await request("install", { profile });
      await status();
    } else if (step === 2) await scan();
    else if (step === 3) {
      const result = await request("launch");
      sessionStorage.removeItem("setup");
      $("primary").disabled = true;
      $("primary").textContent = "Opening dashboard…";
      location.replace(result.url);
    }
  });
act(status);
