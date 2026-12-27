"use strict";

// Saved experiment settings, and "Run again" for a finished run. Both fill the same form.

let profiles = [];
let repeatNotice = "";

async function listProfiles(items, chosen = "") {
  profiles = items || (await api("profiles"));
  $("profileList").innerHTML =
    profiles.map((p) => option(p.name)).join("") || option("", "No saved profiles yet");
  if (chosen) $("profileList").value = chosen;
  if (!items) profileNote("");
  profileControls();
}
function profileNote(text) {
  $("profileNote").textContent = text;
  $("profileNote").hidden = !text;
}
function profileControls() {
  $("profileList").disabled = $("loadProfile").disabled = $("deleteProfile").disabled = !profiles.length;
  for (const el of document.querySelectorAll(".runAgain")) el.disabled = held();
}

function formSettings() {
  const data = test();
  return {
    ...data,
    cold_start: $("coldStart").checked,
    ...(engine === "cassandra" && data.thread_mode === "automatic"
      ? { calibration: calibrationOptions() }
      : {}),
  };
}
// Fill the form in dependency order. Returns a warning when a setting does not fit this cluster.
function applySettings(s) {
  const put = (id, v) => {
    if (v == null) return;
    if ($(id).type === "checkbox") $(id).checked = v;
    else $(id).value = Array.isArray(v) ? v.join(", ") : v;
  };
  if (engine === "cassandra") {
    document.querySelector('input[name="execution"][value="' + s.execution_mode + '"]').checked = true;
    for (const [id, key] of Object.entries({
      repetitions: "repetitions",
      operationCount: "operation_count",
      sweepRates: "sweep_rates",
      datasetSizes: "dataset_sizes",
      sizeProtocol: "size_protocol",
      accessOrder: "access_order",
      datasetPasses: "dataset_passes",
      coverageSeed: "coverage_seed",
    }))
      put(id, s[key]);
    // Full coverage fixes the workload and the distribution. Unlock or fix them before the rest.
    executionControls();
    if ($("coldStart").checked !== s.cold_start) {
      $("coldStart").checked = s.cold_start;
      $("coldStart").onchange();
    }
    put("strictResearch", s.strict_research);
    put("loadRecovery", s.load_recovery);
    put("threadMode", s.thread_mode);
    const c = s.calibration;
    if (c) {
      document.querySelector('input[name="calibrationMode"][value="' + c.mode + '"]').checked = true;
      showCalibrationSize(true);
      put("threadRange", c.threads);
      put("sampleSeconds", c.seconds);
      put("calibrationTimeout", c.timeout_minutes);
      put("saturationPct", c.saturation_pct);
      put("sustainable", c.sustainable);
      put("stabilitySeconds", c.stability_seconds);
    }
    // Later status updates must not replace these counts with the last calibration.
    for (const id of ["threads", "load_threads"]) $(id).dataset.edited = "1";
  }
  for (const key of Object.keys(schema.test)) {
    if ($(key).disabled && ["workload", "distribution", "warmup"].includes(key)) continue;
    put(key, s[key]);
  }
  for (const key of opKeys) put("mix_" + key, s.mix?.[key]);
  put("maxscanlength", s.maxscanlength);
  workloadInfo();
  if (engine === "cassandra") {
    executionControls();
    reliabilityControls();
    threadControls();
    showCalibrationSize();
  }
  targets();
  if (s.node) $("node").value = s.node;
  const missing = s.node && $("node").value !== s.node;
  if (missing) targets();
  preview();
  return missing ? "Node " + s.node + " is not available for this topology change. Choose another." : "";
}

const canRepeat = (m) => !m.kind && !!m.test?.workload && !isLive(m);
function againButton(m) {
  if (!canRepeat(m)) return "";
  return (
    '<div class="actions"><button type="button" class="runAgain" data-again="' +
    esc(m.id) +
    '"' +
    (held() ? " disabled" : "") +
    '>Run again</button><span class="mut">Same settings. You confirm before any data is deleted.</span></div>'
  );
}
async function runAgain(id) {
  if (held()) throw Error("Wait for the current job to finish.");
  const run = await api("runs/" + encodeURIComponent(id) + "/settings");
  const warning = applySettings(run.settings);
  const notes = ["Settings from run " + id + "."];
  const total =
    (run.settings.repetitions || 1) *
    (run.settings.sweep_rates || run.settings.dataset_sizes || [0]).length;
  if (total > 1) notes.push("It was part of a series, so all " + total + " runs are repeated.");
  if (run.calibrated)
    notes.push("The thread counts from its calibration are reused, so the runs stay comparable.");
  if (JSON.stringify([...run.nodes].sort()) !== JSON.stringify([...activeIps()].sort()))
    notes.push("DIFFERENT NODES. The original run used " + run.nodes.join(", ") + ".");
  if (run.defaults.length)
    notes.push("Not recorded in that run, so the default is used · " + run.defaults.join(", ") + ".");
  if (warning) notes.push(warning);
  profileNote(notes.join(" "));
  location.hash = "experiment";
  controls();
  if (warning) return;
  if (run.settings.cold_start) {
    profileNote(
      notes.join(" ") +
        " Cold start needs sudo on each node. Enter the passwords if required and select Run experiment.",
    );
    return;
  }
  if ($("run").disabled) {
    profileNote(notes.join(" ") + " Connect to the nodes in Infrastructure before running.");
    return;
  }
  // The normal button keeps every check and the confirmation of the data removal.
  repeatNotice = notes.join(" ");
  try {
    await $("run").onclick();
  } finally {
    repeatNotice = "";
  }
}

function bindProfiles() {
  // The profile controls are not experiment settings, so they must not trigger a new plan.
  $("profilePanel").oninput = (e) => e.stopPropagation();
  bind("loadProfile", () => {
    const item = profiles.find((p) => p.name === $("profileList").value);
    if (!item) throw Error("Choose a saved profile.");
    const warning = applySettings(item.settings);
    $("profileName").value = item.name;
    profileNote(["Loaded " + item.name + ".", warning].filter(Boolean).join(" "));
  });
  bind("saveProfile", async () => {
    const name = $("profileName").value.trim().replace(/\s+/g, " ");
    if (!name) throw Error("Enter a name for this profile.");
    const settings = formSettings();
    const replace = profiles.some((p) => p.name === name);
    if (replace && !confirm("Replace the saved profile " + name + " with the current settings?")) return;
    await listProfiles(await api("profiles/save", { name, settings, replace }), name);
    profileNote("Saved " + name + ".");
  });
  bind("deleteProfile", async () => {
    const name = $("profileList").value;
    if (!confirm("Delete the saved profile " + name + "? Results are not affected.")) return;
    await listProfiles(await api("profiles/delete", { name }));
    profileNote("Deleted " + name + ".");
  });
  document.addEventListener("click", async (e) => {
    const button = e.target.closest?.("[data-again]");
    if (!button) return;
    message();
    button.disabled = true;
    try {
      await runAgain(button.dataset.again);
    } catch (error) {
      message(error.message);
    } finally {
      button.disabled = held();
    }
  });
}
