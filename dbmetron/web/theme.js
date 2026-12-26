"use strict";
// Apply the saved palette before the stylesheet and dashboard load.
(() => {
  const system = matchMedia("(prefers-color-scheme: dark)");
  const key = "dbmetron.theme";
  let choice = "system";
  try {
    const saved = localStorage.getItem(key);
    if (["light", "dark"].includes(saved)) choice = saved;
  } catch {
    // Private browsing can disable local storage.
  }
  function apply() {
    document.documentElement.dataset.theme =
      choice === "system" ? (system.matches ? "dark" : "light") : choice;
  }
  apply();
  system.addEventListener("change", apply);
  document.addEventListener("DOMContentLoaded", () => {
    const controls = document.querySelectorAll(".themeChoice select");
    for (const control of controls) {
      control.value = choice;
      control.addEventListener("change", () => {
        choice = control.value;
        for (const other of controls) other.value = choice;
        apply();
        try {
          localStorage.setItem(key, choice);
        } catch {
          // Keep the theme active for this page.
        }
      });
    }
  });
})();
